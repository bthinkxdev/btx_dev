"""One person's day, minute by minute: signing in and out, breaks, every lead action (calls, messages, notes, follow-ups planned,
done or moved, stage changes, parked-review decisions), every Task Centre action, every Call or WhatsApp button pressed, and the
sign-off. Read live from records that are never edited, so it cannot drift from what happened; nothing is stored.

The sign-off review and the employee's day page show it; both are for the person's manager, HR and administrators."""
from __future__ import annotations

from datetime import date, datetime

from django.urls import reverse
from django.utils import timezone

from crm.models import BreakPeriod, ContactIntent, DaySignoff, LeadActivity, WorkEvent, WorkPeriod
from crm.models.worktime import END_REASONS, START_SOURCES

LIMIT = 500                     # a day with more than this is cut, newest dropped, and says so

STARTS = dict(START_SOURCES)
ENDS = dict(END_REASONS)


def _bounds(day: date):
    from crm.modules.performance import daily
    return daily._bounds(day)


def _entry(at: datetime, kind: str, tag: str, text: str, url: str = '', quiet: bool = False) -> dict:
    return {'at': at, 'kind': kind, 'tag': tag, 'text': text, 'url': url, 'quiet': quiet}


def entries(user, day: date) -> dict:
    """{'rows': [...oldest first], 'cut': bool, 'counts': {kind: n}}. Each row: at, kind, tag, text, url, quiet."""
    s, e = _bounds(day)
    rows: list[dict] = []
    for p in WorkPeriod.objects.filter(user=user, day=day):
        rows.append(_entry(p.started_at, 'time', 'Signed in', STARTS.get(p.start_source, '')))
        if p.ended_at:
            rows.append(_entry(p.ended_at, 'time', 'Signed out', ENDS.get(p.end_reason, '')))
    for b in BreakPeriod.objects.filter(period__user=user, period__day=day):
        rows.append(_entry(b.started_at, 'time', 'Break', 'Started a break', quiet=True))
        if b.ended_at:
            mins = int((b.ended_at - b.started_at).total_seconds() // 60)
            rows.append(_entry(b.ended_at, 'time', 'Back', f'Back from a {mins}-minute break', quiet=True))
    kinds = dict(LeadActivity.KINDS)
    outcomes = dict(LeadActivity.CALL_OUTCOMES)
    for a in LeadActivity.objects.filter(actor=user, occurred_at__gte=s, occurred_at__lt=e).select_related('lead'):
        tag = 'Parked review' if a.source_label == 'parked_review' else kinds.get(a.kind, a.kind)
        if a.kind == 'call' and a.outcome:
            tag = f'Call: {outcomes.get(a.outcome, a.outcome).lower()}'
        lead = f'{a.lead.code} {a.lead.name}'
        rows.append(_entry(a.occurred_at, 'lead', tag, f'{lead}: {a.summary}' if a.summary else lead,
                           reverse('crm:lead_detail', args=[a.lead_id]), quiet=a.kind == 'system' and a.source_label != 'parked_review'))
    for ev in WorkEvent.objects.filter(actor=user, created_at__gte=s, created_at__lt=e).select_related('task'):
        if ev.task_id:
            rows.append(_entry(ev.created_at, 'task', "Today's work" if ev.kind == 'daylog' else 'Task', f'{ev.task.number} {ev.task.title}: {ev.summary}',
                               reverse('crm:studio_detail', args=[ev.task_id])))
        else:
            rows.append(_entry(ev.created_at, 'task', 'Task', ev.summary))
    channels = dict(ContactIntent.CHANNELS)
    for c in ContactIntent.objects.filter(user=user, clicked_at__gte=s, clicked_at__lt=e).select_related('lead'):
        rows.append(_entry(c.clicked_at, 'press', f'Pressed {channels.get(c.channel, c.channel)}', f'{c.lead.code} {c.lead.name}'
                           + ('' if c.logged_at else ' (nothing logged after)'), reverse('crm:lead_detail', args=[c.lead_id]), quiet=True))
    so = DaySignoff.objects.filter(user=user, day=day).first()
    if so:
        for r in so.rounds.select_related('decided_by'):
            rows.append(_entry(r.requested_at, 'signoff', 'Asked to sign off', f'Request {r.seq}', reverse('crm:signoff_detail', args=[so.pk])))
            if r.decided_at:
                who = r.decided_by.get_full_name() if r.decided_by else 'the system'
                rows.append(_entry(r.decided_at, 'signoff', 'Approved' if r.decision == 'approved' else 'Returned',
                                   f'by {who}' + (f': {r.reason}' if r.reason else ''), reverse('crm:signoff_detail', args=[so.pk])))
    rows.sort(key=lambda r: r['at'])
    counts: dict[str, int] = {}
    for r in rows:
        counts[r['kind']] = counts.get(r['kind'], 0) + 1
    for r in rows:
        r['time'] = timezone.localtime(r['at']).strftime('%H:%M')
    return {'rows': rows[:LIMIT], 'cut': len(rows) > LIMIT, 'counts': counts}
