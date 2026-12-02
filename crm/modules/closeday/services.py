"""Close Day (Part: sales control).

Before a salesperson signs out they close the day. Closing needs three things, and only these:

1. every follow-up that was due today is dealt with: done with a next step, or moved to another day with a reason;
2. every lead newly given to them (in the last few days) has had a first contact logged;
3. if they moved *all* of today's follow-ups to other days, they upload screenshots of the calls or chats they did make.

The old backlog is never part of the gate, so the gate can always be cleared in one working day. Leads in the legacy pool are
left out entirely. The mode is a company setting: off, soft (everything is recorded and shown, nothing blocks) and hard
(signing out needs a closed day). Soft turns into hard by itself after the soft-launch length."""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from crm.core import audit, crypto, india, notify, permissions
from crm.core.forms import validate_upload
from crm.models import CompanySettings, DayClose, DayEvidence, FollowUp, Lead, LeadActivity
from crm.models.contact import ContactIntent
from crm.models.leads import OPEN_STAGES

logger = logging.getLogger('crm.closeday')

GATED_ROLES = ('sales_executive', 'telecaller')
IMAGE_TYPES = ('.png', '.jpg', '.jpeg', '.webp')
UNLOGGED_AFTER = timedelta(minutes=30)


class CloseDayError(Exception):
    pass


def mode() -> str:
    return CompanySettings.get().closeday_mode


def applies_to(user) -> bool:
    """Salespeople who work leads. Managers see the results; they are not gated."""
    from crm.modules.worktime import services as wt
    if not (wt.tracked(user) and permissions.has_role(user, *GATED_ROLES)):
        return False
    from crm.modules.hr.rules import on_leave_ids     # approved leave: nothing to close today
    return user.pk not in on_leave_ids([user.pk])


def _bounds(day):
    start = timezone.make_aware(datetime.combine(day, time.min))
    return start, start + timedelta(days=1)


def gate(user, day=None, now=None) -> dict:
    """Everything that decides whether this person may close the day, and what is left. Read-only."""
    company = CompanySettings.get()
    now = now or timezone.now()
    day = day or india.today()
    start, end = _bounds(day)
    open_leads = {'lead__archived_at__isnull': True, 'lead__stage__in': OPEN_STAGES, 'lead__work_pool': 'active'}

    due = (FollowUp.objects.filter(assignee=user, status='pending', due_at__gte=start, due_at__lt=end, **open_leads)
           .select_related('lead').order_by('due_at'))
    left_followups = list(due)
    done = FollowUp.objects.filter(assignee=user, status='done', completed_at__gte=start, completed_at__lt=end).count()
    moved = (LeadActivity.objects.filter(actor=user, kind='follow_up', occurred_at__gte=start, occurred_at__lt=end,
                                         metadata__event='postponed').values('lead_id').distinct().count())

    since = start - timedelta(days=max(company.closeday_new_lead_days, 1) - 1)
    untouched = list(Lead.objects.filter(owner=user, stage='new', first_contacted_at__isnull=True, archived_at__isnull=True,
                                         work_pool='active', assigned_at__gte=since, assigned_at__lt=end).order_by('assigned_at'))

    evidence = DayEvidence.objects.filter(user=user, day=day).exclude(status='rejected')
    have = evidence.count()
    total_due = len(left_followups) + done + moved
    need = 0
    if total_due and done == 0 and moved > 0:
        need = min(moved, company.closeday_evidence_min)
    cutoff = min(now, end) - UNLOGGED_AFTER
    unlogged = ContactIntent.objects.filter(user=user, clicked_at__gte=start, clicked_at__lt=cutoff, logged_at__isnull=True).count()

    blocked = bool(left_followups or untouched or have < need)
    return {
        'day': day, 'mode': company.closeday_mode, 'user': user,
        'followups_left': left_followups, 'new_leads_left': untouched,
        'due_total': total_due, 'done': done, 'moved': moved,
        'evidence_needed': need, 'evidence_have': have, 'evidence_short': max(need - have, 0),
        'unlogged_contacts': unlogged,
        'ready': not blocked,
        'blockers': len(left_followups) + len(untouched) + max(need - have, 0),
        'closed': DayClose.objects.filter(user=user, day=day).first(),
    }


def snapshot(g: dict) -> dict:
    return {'due_total': g['due_total'], 'done': g['done'], 'moved': g['moved'],
            'followups_left': [{'id': f.pk, 'lead': f.lead_id, 'name': f.lead.name, 'due': f.due_at.isoformat()} for f in g['followups_left']],
            'new_leads_left': [{'lead': l.pk, 'name': l.name} for l in g['new_leads_left']],
            'evidence_needed': g['evidence_needed'], 'evidence_have': g['evidence_have'],
            'unlogged_contacts': g['unlogged_contacts']}


def close_day(user, *, day=None, actor=None, reason: str = '') -> DayClose:
    """Close the day. Hard mode refuses while anything is left, unless a manager closes it for them with a reason."""
    day = day or india.today()
    g = gate(user, day)
    existing = g['closed']
    if existing and existing.status != 'missed' and (g['ready'] or existing.status == 'override'):
        return existing
    company_mode = g['mode']
    override = actor is not None and actor.pk != user.pk
    if g['ready']:
        status = 'closed'
    elif override:
        if not reason.strip():
            raise CloseDayError('Write why this day is being closed with items left.')
        status = 'override'
    elif company_mode == 'hard':
        raise CloseDayError(blocker_text(g))
    else:
        status = 'forced'
    with transaction.atomic():
        row, _ = DayClose.objects.update_or_create(
            user=user, day=day,
            defaults={'status': status, 'mode': company_mode, 'closed_at': timezone.now(), 'snapshot': snapshot(g),
                      'override_by': actor if override else None, 'override_reason': reason.strip()[:300] if override else ''})
        audit.log('closeday.closed' if status == 'closed' else f'closeday.{status}', row, actor=actor or user,
                  changes={'day': day.isoformat(), 'left': g['blockers'], 'moved': g['moved'], 'done': g['done']}, reason=reason)
    if status in ('forced', 'override') and g['blockers']:
        _tell_manager(user, g, status, reason)
    return row


def blocker_text(g: dict) -> str:
    parts = []
    if g['followups_left']:
        parts.append(f"{len(g['followups_left'])} follow-up(s) due today still open")
    if g['new_leads_left']:
        parts.append(f"{len(g['new_leads_left'])} new lead(s) not contacted yet")
    if g['evidence_short']:
        parts.append(f"{g['evidence_short']} more screenshot(s) needed")
    return 'You cannot close the day yet: ' + '; '.join(parts) + '.'


def _tell_manager(user, g, status, reason):
    manager = notify.manager_of(user)
    who = user.get_full_name() or user.get_username()
    body = blocker_text(g).replace('You cannot close the day yet: ', '')
    notify.notify([manager] if manager else notify.users_with_perm('attendance', 'view'),
                  f'{who} closed the day with items left' if status == 'forced' else f'{who}\'s day was closed by a manager',
                  body=(body + (f' Reason: {reason}' if reason else '')), url=reverse('crm:live_board'),
                  event_type='closeday_exception', level='warning', dedupe_key=f'closeday:{user.pk}:{g["day"]}:{status}')


def logout_allowed(user) -> tuple[bool, str]:
    """Used when someone signs out. Soft mode records the day and always allows it; hard mode needs a closed day."""
    if not applies_to(user) or mode() == 'off':
        return True, ''
    today = india.today()
    g = gate(user, today)
    row = g['closed']
    if row and (row.status == 'override' or (row.status in ('closed', 'forced') and g['ready'])):
        return True, ''
    if mode() == 'soft':
        close_day(user, day=today)
        return True, ''
    if g['ready']:
        close_day(user, day=today)           # nothing is left, so closing is automatic
        return True, ''
    return False, blocker_text(g)


# ---------------------------------------------------------------- evidence

def add_evidence(user, upload, *, day=None, lead=None, kind: str = 'call', note: str = '') -> DayEvidence:
    day = day or india.today()
    if day != india.today() and not permissions.has_perm(user, 'attendance', 'edit'):
        raise CloseDayError('Screenshots can only be added for today.')
    try:
        validate_upload(upload, IMAGE_TYPES)
    except ValidationError as exc:
        raise CloseDayError(' '.join(exc.messages)) from exc
    digest = crypto.sha256_file(upload)
    if DayEvidence.objects.filter(sha256=digest).exists():
        raise CloseDayError('This screenshot was already uploaded. Use a new one.')
    if lead is not None and lead.owner_id != user.pk:
        raise CloseDayError('Choose one of your own leads.')
    row = DayEvidence.objects.create(user=user, day=day, lead=lead, kind=kind if kind in ('call', 'chat') else 'call',
                                     image=upload, original_name=upload.name[:255], size=upload.size, sha256=digest, note=note[:300])
    audit.log('closeday.evidence_added', row, actor=user, changes={'day': day.isoformat(), 'sha256': digest})
    return row


def review_evidence(row: DayEvidence, reviewer, *, accept: bool, note: str = '') -> DayEvidence:
    if row.user_id == reviewer.pk:
        raise CloseDayError('You cannot review your own screenshot.')
    if not accept and not note.strip():
        raise CloseDayError('Write why it was rejected.')
    row.status = 'accepted' if accept else 'rejected'
    row.reviewed_by, row.reviewed_at, row.review_note = reviewer, timezone.now(), note.strip()[:300]
    row.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_note'])
    audit.log('closeday.evidence_accepted' if accept else 'closeday.evidence_rejected', row, actor=reviewer, reason=note)
    if not accept:
        notify.notify([row.user], 'A screenshot you uploaded was rejected', body=note, url=reverse('crm:close_day'),
                      event_type='closeday_evidence', level='warning')
    return row


# ---------------------------------------------------------------- soft launch, reminders, missed days

def start_soft_launch(actor=None):
    company = CompanySettings.get()
    company.closeday_mode = 'soft'
    company.closeday_soft_started_on = india.today()
    company.save(update_fields=['closeday_mode', 'closeday_soft_started_on'])
    audit.log('closeday.soft_launch_started', company, actor=actor, changes={'days': company.closeday_soft_days})
    return company


def switch_mode(new_mode: str, actor=None):
    company = CompanySettings.get()
    old = company.closeday_mode
    company.closeday_mode = new_mode
    if new_mode == 'soft' and not company.closeday_soft_started_on:
        company.closeday_soft_started_on = india.today()
    company.save(update_fields=['closeday_mode', 'closeday_soft_started_on'])
    audit.log('closeday.mode_changed', company, actor=actor, changes={'mode': [old, new_mode]})


def gated_users() -> list:
    from django.contrib.auth import get_user_model
    from crm.modules.worktime import services as wt
    users = get_user_model().objects.filter(is_active=True, crm_profile__roles__code__in=GATED_ROLES).distinct()
    return [u for u in wt.tracked_users(users)]


def upgrade_if_due(today=None) -> bool:
    """After the soft-launch length, Close Day turns on for real. Returns True when it did."""
    company = CompanySettings.get()
    today = today or india.today()
    if company.closeday_mode != 'soft':
        return False
    if not company.closeday_soft_started_on:
        company.closeday_soft_started_on = today      # soft was switched on from the settings page: the week starts now
        company.save(update_fields=['closeday_soft_started_on'])
        return False
    if today < company.closeday_soft_started_on + timedelta(days=company.closeday_soft_days):
        return False
    switch_mode('hard')
    notify.notify(list(notify.owners()) + list(notify.users_with_perm('attendance', 'view')),
                  'Close Day is now on', body='The soft launch is over. Salespeople must close the day before signing out.',
                  url=reverse('crm:live_board'), event_type='closeday_hard', level='info', dedupe_key=f'closeday-hard:{today}')
    return True


def mark_missed(day=None) -> int:
    """Days that had work but were never closed are recorded as missed, with what was left, and the manager is told."""
    from crm.models import WorkPeriod
    if mode() == 'off':
        return 0
    day = day or (india.today() - timedelta(days=1))
    n = 0
    for user in gated_users():
        if DayClose.objects.filter(user=user, day=day).exists() or not WorkPeriod.objects.filter(user=user, day=day).exists():
            continue
        g = gate(user, day)
        DayClose.objects.create(user=user, day=day, status='missed', mode=g['mode'], snapshot=snapshot(g))
        audit.log('closeday.missed', user, actor=None, changes={'day': day.isoformat(), 'left': g['blockers']},
                  object_type='user', object_id=str(user.pk))
        manager = notify.manager_of(user)
        who = user.get_full_name() or user.get_username()
        notify.notify([manager] if manager else notify.users_with_perm('attendance', 'view'), f'{who} did not close {day:%d %b}',
                      body=blocker_text(g).replace('You cannot close the day yet: ', '') if g['blockers'] else 'Nothing was left open.',
                      url=reverse('crm:live_board'), event_type='closeday_missed', level='warning',
                      dedupe_key=f'closeday-missed:{user.pk}:{day}')
        n += 1
    return n


def remind(now=None) -> int:
    """An hour before the end of the working day, everyone clocked in who still has items is reminded once."""
    from crm.models import WorkPeriod
    company = CompanySettings.get()
    if company.closeday_mode == 'off':
        return 0
    now = now or timezone.now()
    local = timezone.localtime(now)
    if local.hour < company.work_end_hour - 1 or local.hour >= company.work_end_hour + 2 or not india.is_working_day(local.date()):
        return 0
    here = set(WorkPeriod.objects.filter(ended_at__isnull=True).values_list('user_id', flat=True))
    n = 0
    for user in gated_users():
        if user.pk not in here:
            continue
        g = gate(user, local.date(), now)
        if g['closed'] or not g['blockers']:
            continue
        notify.notify([user], 'Close your day', body=blocker_text(g).replace('You cannot close the day yet: ', 'Left: '),
                      url=reverse('crm:close_day'), event_type='closeday_reminder', level='warning',
                      dedupe_key=f'closeday-remind:{user.pk}:{local.date()}')
        n += 1
    return n


def report_block(user, day) -> dict | None:
    """What the daily report says about Close Day. Nothing for people who are not gated or when it is switched off."""
    if not applies_to(user) or mode() == 'off':
        return None
    row = DayClose.objects.filter(user=user, day=day).first()
    if row is None:
        return None
    s = row.snapshot or {}
    return {'status': row.status, 'closed_at': timezone.localtime(row.closed_at).strftime('%H:%M'),
            'due': s.get('due_total', 0), 'done': s.get('done', 0), 'moved': s.get('moved', 0),
            'left': len(s.get('followups_left', [])) + len(s.get('new_leads_left', [])),
            'screenshots': DayEvidence.objects.filter(user=user, day=day).exclude(status='rejected').count()}
