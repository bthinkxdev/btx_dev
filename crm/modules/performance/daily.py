"""The daily report: what a person did today, short enough to paste into a chat and complete enough to need nothing else.

Content, in order: working time and when the CRM first and last saw them work, then (for sales) leads, calls and meetings,
follow-ups (today's, done and left, and new ones planned), the parked-lead review, wins, quotations, collections and clients
onboarded, then tasks and client deliverables. Lines with nothing to say are left out except the core sales lines,
because a zero there is information. Each report is frozen with a code; changing the day afterwards makes a new version."""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.core import signing
from django.db.models import Count, Max, Min, Q, Sum
from django.utils import timezone

from crm.core import attribution, india, permissions
from crm.core.money import ZERO
from crm.models import DailyReport

logger = logging.getLogger('crm.dailyreport')

SALES_ROLES = ('sales_executive', 'sales_manager', 'telecaller')
# A Task Centre task leaves the person's hands when it moves to one of these: sent for review, approved or delivered.
HANDED_ON = ('internal_review', 'supervisor_review', 'client_review', 'approved', 'scheduled', 'delivered')
ON_TIME_GRACE = timedelta(hours=1)
ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
TOKEN_SALT = 'crm-daily-report'
TOKEN_MAX_AGE = 12 * 3600      # the sign-in page with the report can stay open on a phone all evening
MAX_NAMES = 3
AUTO_CANCELLED = ['Lead won', 'Lead lost', 'Assignee offboarded']   # follow-ups the system closed, not the person
REPEAT_WITHIN = timedelta(minutes=10)                              # the same lead's follow-up marked done again this soon
LATE_START = timedelta(hours=2)                                    # first CRM work this long after signing in is flagged


def is_sales(user) -> bool:
    return bool(permissions.has_role(user, *SALES_ROLES))


def _bounds(day: date):
    s = timezone.make_aware(datetime.combine(day, time.min))
    return s, s + timedelta(days=1)


def _money(v) -> str:
    from crm.templatetags.crm_tags import inr0
    return inr0(v)


def _names(items, limit: int = MAX_NAMES) -> str:
    items = [str(i) for i in items if i]
    extra = len(items) - limit
    return ', '.join(items[:limit]) + (f' +{extra} more' if extra > 0 else '')


# ---------------------------------------------------------------- the numbers

def build(user, day: date, now: datetime | None = None) -> dict:
    from crm.models import Client, Deliverable, DeliverableAsset, FollowUp, Lead, LeadActivity, Quotation, WorkTask
    from crm.models.work import ACTIVE
    from crm.modules.leads import pool
    from crm.modules.worktime import services as wt
    from crm.models.leads import OPEN_STAGES
    now = now or timezone.now()
    s, e = _bounds(day)
    uid = [user.pk]
    t = wt.day_summary(user, day, now)
    d: dict = {
        'name': user.get_full_name() or user.get_username(), 'day': day.isoformat(), 'sales': is_sales(user),
        'time': {'in': timezone.localtime(t['first_in']).strftime('%H:%M') if t['first_in'] else None,
                 'out': timezone.localtime(t['last_out']).strftime('%H:%M') if t['last_out'] else None,
                 'worked': t['worked_text'], 'break': t['break_text'], 'breaks': t['break_count'], 'worked_seconds': t['worked']},
        'activity': _activity(user, s, e),
    }
    if d['sales']:
        created = Lead.objects.filter(created_by=user, created_at__gte=s, created_at__lt=e)
        assigned = Lead.objects.filter(owner=user, assigned_at__gte=s, assigned_at__lt=e)
        acts = LeadActivity.objects.filter(actor=user, occurred_at__gte=s, occurred_at__lt=e)
        kinds = {r['kind']: r['n'] for r in acts.values('kind').annotate(n=Count('id'))}
        fus_done = FollowUp.objects.filter(assignee=user, status='done', completed_at__gte=s, completed_at__lt=e)
        on_time = sum(1 for f in fus_done.only('due_at', 'completed_at') if f.completed_at <= f.due_at + ON_TIME_GRACE)
        skipped = FollowUp.objects.filter(assignee=user, status='cancelled', completed_at__gte=s, completed_at__lt=e).exclude(
            notes__in=AUTO_CANCELLED)
        due = FollowUp.objects.filter(assignee=user, due_at__gte=s, due_at__lt=e).exclude(status='cancelled', notes__in=AUTO_CANCELLED)
        parked = pool.day_summary(user, day)
        pending = FollowUp.objects.filter(assignee=user, status='pending', lead__work_pool='active')
        won = Lead.objects.filter(attribution.won_q(uid), stage='won', won_at__gte=s, won_at__lt=e)
        quotes = Quotation.objects.filter(owner=user, sent_at__gte=s, sent_at__lt=e, version=1)
        paid = [(p.client.display_name, p.amount) for p in attribution_payments(user, day)]
        onboarded = Client.objects.filter(created_at__gte=s, created_at__lt=e).filter(
            Q(source_lead__credited_to=user) | Q(source_lead__credited_to__isnull=True, source_lead__owner=user) |
            Q(source_lead__isnull=True, owner=user))
        openq = Lead.objects.filter(owner=user, stage__in=OPEN_STAGES, archived_at__isnull=True, work_pool='active')
        d['sales_data'] = {
            'leads_new': created.count(), 'leads_new_value': str(created.aggregate(v=Sum('value'))['v'] or ZERO),
            'leads_assigned': assigned.count(), 'leads_assigned_value': str(assigned.aggregate(v=Sum('value'))['v'] or ZERO),
            'calls': kinds.get('call', 0), 'connected': acts.filter(kind='call', outcome='connected').count(),
            'meetings': kinds.get('meeting', 0), 'messages': kinds.get('email', 0) + kinds.get('whatsapp', 0),
            'fu_done': fus_done.count(), 'fu_on_time': on_time, 'fu_skipped': skipped.count(), 'fu_pending': pending.count(),
            'fu_due_now': pending.filter(due_at__lt=e).count(),
            'won': won.count(), 'won_value': str(won.aggregate(v=Sum('won_value'))['v'] or ZERO),
            'lost': Lead.objects.filter(owner=user, stage='lost', lost_at__gte=s, lost_at__lt=e).count(),
            'quotes': quotes.count(), 'quotes_value': str(quotes.aggregate(v=Sum('grand_total'))['v'] or ZERO),
            'collected': str(sum((a for _, a in paid), ZERO)), 'collected_from': [f'{n} {_plain(a)}' for n, a in paid],
            'clients': onboarded.count(), 'client_names': [c.display_name for c in onboarded[:5]],
            'open_leads': openq.count(), 'open_value': str(openq.aggregate(v=Sum('value'))['v'] or ZERO),
            'leads_worked': acts.values('lead_id').distinct().count(),
            'fu_due': due.count(), 'fu_due_done': due.filter(status='done', completed_at__lt=e).count(), 'fu_left': due.filter(Q(status='pending') | Q(status='done', completed_at__gte=e)).count(),
            'fu_planned': FollowUp.objects.filter(created_by=user, created_at__gte=s, created_at__lt=e).count(),
            'parked_offered': parked['offered'], 'parked_decided': parked['worked'] + parked['put_back'] + parked['closed'],
            'repeats': _repeats(user, s, e),
        }
    mine = WorkTask.objects.filter(assignee=user, archived_at__isnull=True)
    handed = mine.filter(status__in=HANDED_ON, status_changed_at__gte=s, status_changed_at__lt=e)
    d['tasks'] = {
        'done': handed.count(), 'titles': [f'{t.number} {t.title}' for t in handed[:5]],
        'open': mine.filter(status__in=ACTIVE).count(),
        'overdue': mine.filter(status__in=ACTIVE, deadline__lt=day).count(),
    }
    delivered = Deliverable.objects.filter(delivered_by=user, delivered_at__gte=s, delivered_at__lt=e).select_related('client')
    kinds_done: dict[str, int] = {}
    for x in delivered:
        key = x.category or x.title
        kinds_done[key] = kinds_done.get(key, 0) + max(x.quantity_done, 1)
    open_states = ['upcoming', 'in_progress', 'in_review', 'awaiting_client']
    d['deliverables'] = {
        'delivered': delivered.count(), 'by_kind': kinds_done, 'clients': sorted({x.client.display_name for x in delivered}),
        'files': DeliverableAsset.objects.filter(added_by=user, created_at__gte=s, created_at__lt=e).count(),
        'pending': Deliverable.objects.filter(assignee=user, status__in=open_states, due_date__lte=day).count(),
        'missed': Deliverable.objects.filter(assignee=user, missed_at__gte=s, missed_at__lt=e).count(),
    }
    return d


def _activity(user, s, e) -> dict:
    """When the CRM first and last saw this person do something themselves today, and how many things: lead work (calls, notes,
    follow-ups, stage changes, parked-review decisions) and Task Centre work. Signing in alone is not work."""
    from crm.models import LeadActivity, WorkEvent
    leads = LeadActivity.objects.filter(actor=user, occurred_at__gte=s, occurred_at__lt=e)
    tasks = WorkEvent.objects.filter(actor=user, created_at__gte=s, created_at__lt=e)
    a, b = leads.aggregate(a=Min('occurred_at'), b=Max('occurred_at')), tasks.aggregate(a=Min('created_at'), b=Max('created_at'))
    first = min((x for x in (a['a'], b['a']) if x), default=None)
    last = max((x for x in (a['b'], b['b']) if x), default=None)
    clock = lambda m: timezone.localtime(m).strftime('%H:%M') if m else None   # noqa: E731
    return {'first': clock(first), 'last': clock(last), 'actions': leads.exclude(kind='system').count() + tasks.count()}


def _repeats(user, s, e) -> int:
    """Follow-ups marked done on a lead whose follow-up the same person had marked done minutes before: two results for one call."""
    from crm.models import FollowUp
    n, prev = 0, {}
    for lead_id, at in (FollowUp.objects.filter(completed_by=user, status='done', completed_at__gte=s, completed_at__lt=e)
                        .order_by('completed_at').values_list('lead_id', 'completed_at')):
        if lead_id in prev and at - prev[lead_id] <= REPEAT_WITHIN:
            n += 1
        prev[lead_id] = at
    return n


def _plain(v) -> str:
    return f'{Decimal(v):,.0f}'


def attribution_payments(user, day: date):
    from crm.models import Payment
    qs = Payment.objects.filter(status__in=attribution.COUNTED, payment_date=day).select_related('client__source_lead')
    return [p for p in qs if attribution.payment_credit_id(p) == user.pk]


# ---------------------------------------------------------------- the words

def render(d: dict) -> str:
    day = date.fromisoformat(d['day'])
    t = d['time']
    when = (f"In {t['in']} | Out {t['out'] or 'still working'} | Worked {t['worked']} | Break {t['break']}" if t['in']
            else 'No login recorded')
    out = [f"DAILY REPORT | {d['name']}", f'{day:%a %d %b %Y}', when]
    a = d['activity']
    if t['in']:
        out.append(f"Work in the CRM: first {a['first']}, last {a['last']} ({a['actions']} actions)" if a['first'] else 'Work in the CRM: nothing logged')
    s = d.get('sales_data')
    if s:
        out += ['', 'SALES',
                f"Leads: {s['leads_new']} new ({_money(Decimal(s['leads_new_value']))}), {s['leads_assigned']} assigned ({_money(Decimal(s['leads_assigned_value']))}) | {s['leads_worked']} worked",
                f"Calls: {s['calls']} ({s['connected']} connected) | Meetings {s['meetings']} | Messages {s['messages']}",
                f"Today's follow-ups: {s['fu_due_done']} of {s['fu_due']} done, {s['fu_left']} left | {s['fu_planned']} new planned",
                f"Follow-ups: {s['fu_done']} done ({s['fu_on_time']} on time), {s['fu_skipped']} skipped | {s['fu_pending']} pending ({s['fu_due_now']} due now)"]
        if s['parked_offered']:
            out.append(f"Parked leads reviewed: {s['parked_decided']} of {s['parked_offered']}")
        if s['repeats']:
            out.append(f"Same follow-up marked done twice: {s['repeats']}")
        out += [f"Won: {s['won']} ({_money(Decimal(s['won_value']))})" + (f" | Lost {s['lost']}" if s['lost'] else ''),
                f"Collected: {_money(Decimal(s['collected']))}" + (f" ({_names(s['collected_from'])})" if s['collected_from'] else '')]
        if s['quotes']:
            out.append(f"Quotations sent: {s['quotes']} ({_money(Decimal(s['quotes_value']))})")
        if s['clients']:
            out.append(f"Clients onboarded: {s['clients']} ({_names(s['client_names'])})")
        out.append(f"Pipeline: {s['open_leads']} open leads, {_money(Decimal(s['open_value']))}")
    k = d['tasks']
    if k['done'] or k['open']:
        line = f"Finished or sent for review: {k['done']}" + (f" ({_names(k['titles'])})" if k['titles'] else '')
        line += f" | Open {k['open']}" + (f" | Overdue {k['overdue']}" if k['overdue'] else '')
        out += ['', 'TASKS', line]
    q = d['deliverables']
    if q['delivered'] or q['pending'] or q['files'] or q['missed']:
        kinds = ', '.join(f'{n} {name}' for name, n in sorted(q['by_kind'].items(), key=lambda kv: (-kv[1], kv[0])))
        line = f"Delivered: {q['delivered']}" + (f' - {kinds}' if kinds else '') + (f" ({_names(q['clients'])})" if q['clients'] else '')
        extra = [f"Files added {q['files']}" if q['files'] else '', f"Pending {q['pending']}" if q['pending'] else '',
                 f"Missed {q['missed']}" if q['missed'] else '']
        out += ['', 'CLIENT DELIVERABLES', ' | '.join([line] + [x for x in extra if x])]
    return '\n'.join(out)


# ---------------------------------------------------------------- codes and the frozen copy

def _check(user_id, day: date, seq: int, digest: str, rand: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), f'{user_id}|{day}|{seq}|{digest}|{rand}'.encode(), hashlib.sha256).hexdigest()[:2].upper()


def _new_code(user, day: date, seq: int, digest: str) -> str:
    while True:
        rand = ''.join(secrets.choice(ALPHABET) for _ in range(4))
        code = f'DR{day:%y%m%d}-{rand}-{_check(user.pk, day, seq, digest, rand)}'
        if not DailyReport.objects.filter(code=code).exists():
            return code


def generate(user, day: date | None = None, now: datetime | None = None) -> DailyReport | None:
    """Freeze the report for this person and day. If nothing changed since the last one, that one is returned."""
    from crm.modules.worktime import services as wt
    if not wt.tracked(user):
        return None
    now = now or timezone.now()
    day = day or wt.local_day(now)
    data = build(user, day, now)
    body = render(data)
    digest = hashlib.sha256(body.encode()).hexdigest()
    last = DailyReport.objects.filter(user=user, day=day).order_by('-seq').first()
    if last is not None and last.digest == digest:
        return last
    seq = (last.seq if last else 0) + 1
    code = _new_code(user, day, seq, digest)
    return DailyReport.objects.create(user=user, day=day, seq=seq, code=code, text=f'{body}\nCode: {code}', data=data, digest=digest)


def verify(report: DailyReport) -> bool:
    """True when the stored report still matches the code it was issued under: nothing in it was altered afterwards."""
    body = report.text.rsplit('\nCode: ', 1)[0]
    if hashlib.sha256(body.encode()).hexdigest() != report.digest:
        return False
    parts = report.code.split('-')
    return len(parts) == 3 and _check(report.user_id, report.day, report.seq, report.digest, parts[1]) == parts[2]


def same_text(report: DailyReport, pasted: str) -> bool:
    norm = lambda t: '\n'.join(line.strip() for line in (t or '').replace('\r', '').strip().split('\n') if line.strip())
    return norm(report.text) == norm(pasted)


def token_for(report: DailyReport) -> str:
    return signing.dumps({'r': report.pk}, salt=TOKEN_SALT)


def report_from_token(token: str) -> DailyReport | None:
    try:
        data = signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)
    except signing.BadSignature:
        return None
    return DailyReport.objects.filter(pk=data.get('r')).select_related('user').first()


def mark_shown(report: DailyReport) -> None:
    DailyReport.objects.filter(pk=report.pk, shown_at__isnull=True).update(shown_at=timezone.now())


# ---------------------------------------------------------------- the table

def _minutes(hhmm: str | None) -> int | None:
    if not hhmm:
        return None
    h, m = hhmm.split(':')
    return int(h) * 60 + int(m)


def sheet(d: dict) -> list[dict]:
    """The day as rows of measure and value, the same on the sign-off review, the employee's Daily tab and their day page.
    Reports saved before a measure existed show a dash for it. `tone` is 'bad' or 'warn' when the value needs a look."""
    t, a, s = d['time'], d.get('activity') or {}, d.get('sales_data')
    rows: list[dict] = []

    def row(key, label, value, tone=''):
        rows.append({'key': key, 'label': label, 'value': '—' if value in (None, '') else value, 'tone': tone})

    row('in', 'Signed in', f"{t['in']} to {t['out'] or 'still working'}" if t['in'] else 'No login', '' if t['in'] else 'bad')
    row('worked', 'Worked', f"{t['worked']}" + (f" ({t['break']} break)" if t.get('breaks') else ''))
    if 'activity' in d:
        late = a.get('first') and t['in'] and _minutes(a['first']) - _minutes(t['in']) >= LATE_START.total_seconds() // 60
        row('first', 'First work in the CRM', a.get('first') or ('Nothing logged' if t['in'] else None),
            'bad' if t['in'] and not a.get('first') else 'warn' if late else '')
        row('last', 'Last work in the CRM', a.get('last'))
        row('actions', 'Actions in the CRM', a.get('actions'))
    if s:
        row('leads', 'Leads worked', s.get('leads_worked'))
        row('calls', 'Calls logged', f"{s['calls']} ({s['connected']} connected)")
        row('fu_done', 'Follow-ups completed', s['fu_done'])
        if 'fu_due' in s:
            row('fu_left', "Today's follow-ups left undone", f"{s['fu_left']} of {s['fu_due']}", 'bad' if s['fu_left'] else '')
        row('planned', 'New follow-ups planned', s.get('fu_planned'))
        row('won', 'Won', f"{s['won']} ({_money(Decimal(s['won_value']))})" if s['won'] else 0)
        row('lost', 'Marked lost', s['lost'])
        row('quotes', 'Quotations sent', s['quotes'])
        row('collected', 'Collected', _money(Decimal(s['collected'])) if Decimal(s['collected']) else 0)
        if 'parked_offered' in s:
            row('parked', 'Parked leads reviewed', f"{s['parked_decided']} of {s['parked_offered']}" if s['parked_offered'] else 'None given',
                'warn' if s['parked_decided'] < s['parked_offered'] else '')
        row('repeats', 'Same follow-up marked done twice', s.get('repeats'), 'warn' if s.get('repeats') else '')
    k, q = d['tasks'], d['deliverables']
    row('tasks_done', 'Tasks finished or sent for review', k['done'])
    row('tasks_open', 'Open tasks', f"{k['open']}" + (f" ({k['overdue']} overdue)" if k['overdue'] else ''), 'bad' if k['overdue'] else '')
    if q['delivered'] or q['pending'] or q['files'] or q['missed']:
        row('delivered', 'Client deliverables delivered', q['delivered'])
        row('files', 'Files added', q['files'])
        if q['missed']:
            row('missed', 'Deliverables missed', q['missed'], 'bad')
    return rows


MAX_HISTORY_DAYS = 93


def history(user, start: date, end: date, now: datetime | None = None) -> dict:
    """One person's days between two dates, newest first, with totals: the saved report of each day, today's figures so far when
    they have not signed out yet, and the working days that have no report. Days with figures also come as a table, `grid`:
    one row per measure, one column per day in `days` (oldest first); days without figures are in `gaps`. Reads only."""
    from crm.models import DaySignoff, Employee, WorkPeriod
    from crm.modules.hr import rules
    from crm.modules.worktime import services as wt
    now = now or timezone.now()
    today = wt.local_day(now)
    end = min(end, today)
    start = max(start, end - timedelta(days=MAX_HISTORY_DAYS - 1))
    latest = {}
    for r in DailyReport.objects.filter(user=user, day__range=(start, end)).order_by('seq'):
        latest[r.day] = r
    logins = wt.range_summaries([user.pk], start, end, now).get(user.pk, {}) if end >= start else {}
    emp = Employee.objects.filter(user=user).first()
    first = max(start, emp.joining_date) if emp else start
    recording_since = WorkPeriod.objects.order_by('day').values_list('day', flat=True).first()
    if recording_since:
        first = max(first, recording_since)
    working = set(india.working_days_list(first, end)) if recording_since and end >= first else set()
    away = rules.leave_days(emp, start, end) if emp and end >= start else set()
    signoffs = dict(DaySignoff.objects.filter(user=user, day__range=(start, end)).values_list('day', 'status'))
    labels = dict(DaySignoff._meta.get_field('status').choices)
    rows = []
    totals = {'reports': 0, 'worked_seconds': 0, 'calls': 0, 'connected': 0, 'meetings': 0, 'fu_done': 0, 'won': 0,
              'collected': ZERO}
    for day in sorted(set(latest) | set(logins) | working, reverse=True):
        report, s = latest.get(day), logins.get(day)
        row = {'day': day, 'report': report, 'data': None, 'text': '', 'live': False, 'note': '', 'sheet': [],
               'signoff': labels.get(signoffs.get(day), '')}
        if day == today and s and (report is None or s['state'] in ('working', 'break')):
            row['data'] = build(user, day, now)
            row['text'], row['live'], row['report'] = render(row['data']), True, None
        elif report is not None:
            row['data'], row['text'] = report.data, report.text
        elif s:
            row['note'] = f"Logged in, no report saved ({s['worked_text']} worked)"
        else:
            row['note'] = 'On leave' if day in away else 'No login'
        d = row['data']
        if d:
            row['sheet'] = sheet(d)
            totals['reports'] += 1
            totals['worked_seconds'] += d['time'].get('worked_seconds', 0)
            sales = d.get('sales_data')
            if sales:
                for key in ('calls', 'connected', 'meetings', 'fu_done', 'won'):
                    totals[key] += sales[key]
                totals['collected'] += Decimal(sales['collected'])
        rows.append(row)
    totals['worked_text'] = wt.fmt_hm(totals['worked_seconds'])
    measures: dict[str, str] = {}
    for row in rows:                                   # newest first, so the newest report's measures set the order
        for c in row['sheet']:
            measures.setdefault(c['key'], c['label'])
    days = [row for row in reversed(rows) if row['sheet']]          # oldest first, read left to right
    by_day = [{c['key']: c for c in row['sheet']} for row in days]
    grid = [{'label': label, 'cells': [have.get(key, {'value': '—', 'tone': ''}) for have in by_day]} for key, label in measures.items()]
    return {'rows': rows, 'totals': totals, 'start': start, 'end': end, 'days': days, 'grid': grid,
            'gaps': [row for row in rows if not row['sheet']]}


def pending_for(user) -> DailyReport | None:
    """An earlier day's report the person has never been shown (their day was closed for them, not by them)."""
    from crm.modules.worktime import services as wt
    if not wt.tracked(user):
        return None
    return (DailyReport.objects.filter(user=user, shown_at__isnull=True, day__lt=india.today()).order_by('-day', '-seq').first())
