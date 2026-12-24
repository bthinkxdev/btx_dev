"""The operations manager's day: who is in, what each department did, the checklist ticks and the combined report to the CEO.

The report is one per day. The manager writes the unresolved issues, the decisions the CEO must take and tomorrow's priorities; the
department figures are taken from the live data and frozen when the report is sent. A sent report does not change."""
from __future__ import annotations

from datetime import date, datetime

from django.conf import settings
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from crm.core import audit, notify
from crm.models import ChecklistTick, DaySignoff, TeamDayReport
from crm.modules.performance import daily
from crm.modules.worktime import services as wt

from .checklist import ITEM_KEYS, SECTIONS
from .figures import Figures

NO_DEPARTMENT = 'No department'
SIGNOFF_LABELS = {None: 'Not asked', 'requested': 'Waiting', 'returned': 'Returned', 'approved': 'Signed off', 'missed': 'Missed'}


class ReportError(Exception):
    pass


def _name(user) -> str:
    return user.get_full_name() or user.get_username()


# ---------------------------------------------------------------- people

def people() -> list:
    return [u for u in wt.tracked_users() if u.is_active]


def departments(users: list) -> dict:
    """{department name: [users]}, in the order the departments were made, people without one last."""
    out: dict = {}
    for u in sorted(users, key=lambda u: (_dept_order(u), u.first_name)):
        out.setdefault(_dept_name(u), []).append(u)
    return out


def _dept(u):
    profile = getattr(u, 'crm_profile', None)
    return profile.department if profile and profile.department_id else None


def _dept_name(u) -> str:
    d = _dept(u)
    return d.name if d else NO_DEPARTMENT


def _dept_order(u) -> int:
    d = _dept(u)
    return d.pk if d else 10 ** 9


def person_rows(day: date, users: list, now: datetime | None = None) -> list[dict]:
    """One line a person: their working state, today's sign-off and today's work in numbers."""
    now = now or timezone.now()
    times = {uid: days.get(day) for uid, days in wt.range_summaries([u.pk for u in users], day, day, now).items()}
    signoffs = {s.user_id: s for s in DaySignoff.objects.filter(day=day, user__in=users)}
    rows = []
    for u in users:
        d = daily.build(u, day, now)
        t, s = times.get(u.pk), signoffs.get(u.pk)
        rows.append({
            'user': u, 'department': _dept_name(u), 'state': t['state'] if t else 'none', 'worked': d['time']['worked'],
            'in': d['time']['in'], 'out': d['time']['out'], 'signoff': s, 'signoff_status': s.status if s else None,
            'signoff_label': SIGNOFF_LABELS[s.status if s else None], 'tasks': d['tasks'], 'sales': d.get('sales_data'),
        })
    return rows


# ---------------------------------------------------------------- checklist

def ticks(user, day: date) -> dict:
    """{item key: time ticked} for this person's checklist that day."""
    return {t.item: t.ticked_at for t in ChecklistTick.objects.filter(user=user, day=day)}


def tick(user, day: date, item: str, on: bool) -> None:
    if item not in ITEM_KEYS:
        raise ReportError('Unknown checklist item.')
    if on:
        try:
            with transaction.atomic():
                ChecklistTick.objects.create(user=user, day=day, item=item)
        except IntegrityError:
            pass                                      # already ticked: ticking twice is the same as once
    else:
        ChecklistTick.objects.filter(user=user, day=day, item=item).delete()


def checklist(user, day: date, figures: dict) -> list[dict]:
    done = ticks(user, day)
    return [{'letter': letter, 'title': title, 'when': when,
             'items': [{'key': k, 'text': text, 'figure': figures.get(fig) if fig else None, 'ticked_at': done.get(k)} for k, text, fig in items],
             'done': sum(1 for k, _, _ in items if k in done), 'total': len(items)}
            for letter, title, when, items in SECTIONS]


# ---------------------------------------------------------------- the report

def summary(day: date, now: datetime | None = None) -> dict:
    """The day by department, as stored in the report: plain JSON."""
    now = now or timezone.now()
    users = people()
    figs = Figures(day, users, departments(users))
    out = []
    for dept, rows in group(person_rows(day, users, now)).items():
        out.append({'name': dept, 'people': [{
            'name': _name(r['user']), 'worked': r['worked'], 'in': r['in'], 'out': r['out'], 'signoff': r['signoff_label'],
            'done': r['tasks']['done'], 'titles': r['tasks']['titles'], 'open': r['tasks']['open'], 'overdue': r['tasks']['overdue'],
            'sales': {k: r['sales'][k] for k in ('calls', 'connected', 'fu_done', 'fu_due_now', 'won', 'won_value', 'quotes', 'collected')}
            if r['sales'] else None,
        } for r in rows]})
    keys = ('finished_today', 'tasks_overdue', 'unassigned', 'with_client', 'bugs_open', 'tests_failing', 'followups_overdue',
            'enquiries_today', 'won_today', 'tickets_open', 'collections_overdue', 'signoffs_all')
    return {'departments': out, 'figures': {k: figs.get(k) for k in keys}, 'built_at': now.isoformat()}


def group(rows: list[dict]) -> dict:
    out: dict = {}
    for r in rows:
        out.setdefault(r['department'], []).append(r)
    return out


def report_for(day: date) -> TeamDayReport | None:
    return TeamDayReport.objects.filter(day=day).select_related('author').first()


def save(day: date, author, *, issues: str, decisions: str, priorities: str) -> TeamDayReport:
    with transaction.atomic():
        r = TeamDayReport.objects.select_for_update().filter(day=day).first()
        if r and r.is_sent:
            raise ReportError('This report was already sent.')
        if r is None:
            r = TeamDayReport(day=day, author=author)
        r.author, r.issues, r.decisions, r.priorities = author, issues.strip()[:8000], decisions.strip()[:8000], priorities.strip()[:8000]
        r.save()
    return r


def recipients(author) -> list:
    """The author's manager (the CEO for the operations manager); the other owners when they have none."""
    m = notify.manager_of(author)
    if m is not None and m.is_active and m.pk != author.pk:
        return [m]
    return [o for o in notify.owners() if o.pk != author.pk]


def send(day: date, author, now: datetime | None = None, **notes) -> TeamDayReport:
    now = now or timezone.now()
    r = save(day, author, **notes)
    to = recipients(author)
    if not to:
        raise ReportError('Nobody to send the report to. Set your manager first.')
    with transaction.atomic():
        r = TeamDayReport.objects.select_for_update().get(pk=r.pk)
        if r.is_sent:
            raise ReportError('This report was already sent.')
        r.summary, r.sent_at, r.sent_to = summary(day, now), now, [_name(u) for u in to]
        r.save(update_fields=['summary', 'sent_at', 'sent_to', 'updated_at'])
        audit.log('teamday.report_sent', r, actor=author, changes={'day': day.isoformat(), 'to': r.sent_to})
    url = reverse('crm:team_report') + f'?day={day.isoformat()}'
    title = f'Team report for {day:%d %b}'
    text = _plain(r)
    notify.notify(to, title, body=text, url=url, event_type='team_report', level='info', dedupe_key=f'team-report:{day}')
    for u in to:                                       # the email carries the whole report; the notification only its start
        if u.email:
            notify.send_email(u.email, title, f'{text}\n\n{settings.SITE_BASE_URL}{url}', template_code='team_report', sent_by=author, obj=r)
    return r


def _plain(r: TeamDayReport) -> str:
    """The report as text, for the notification and its email."""
    lines = [f'Team report for {r.day:%d %b %Y}, from {_name(r.author)}.', '']
    for dept in r.summary.get('departments', []):
        lines.append(dept['name'].upper())
        for p in dept['people']:
            line = f"- {p['name']}: {p['worked'] or '0m'} worked, {p['signoff'].lower()}; {p['done']} finished, {p['open']} open"
            if p['overdue']:
                line += f", {p['overdue']} late"
            if p['sales']:
                s = p['sales']
                line += f"; {s['calls']} calls, {s['fu_done']} follow-ups, {s['won']} won"
            lines.append(line)
        lines.append('')
    for title, text in (('UNRESOLVED ISSUES', r.issues), ('DECISIONS FOR THE CEO', r.decisions), ("TOMORROW'S PRIORITIES", r.priorities)):
        if text:
            lines += [title, text, '']
    return '\n'.join(lines).strip()
