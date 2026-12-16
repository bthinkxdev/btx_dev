"""The monthly round for a client on a retainer, kept moving without anyone having to remember it.

* **Making the work.** A plan item marked "send to the studio automatically" gets its studio tasks a few days before each due date.
* **Keeping step.** When a monthly promise is moved, skipped or cancelled (by hand, a plan change, a renewal or the end of the
  agreement), the studio tasks made from it follow. Work nobody has started is cancelled; work already being made is never cancelled
  behind anyone's back, the coordinator is told instead.
* **Escalating.** Work that is late, unclaimed or stuck becomes an exception with an owner, stays listed until the problem is gone, and
  is raised higher when it gets worse.
* **Reporting.** The studio's part of a client's month, in words safe to send to the client, and a nudge to send it."""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from crm.core import audit, india, notify, ops, permissions
from crm.models import (AdRecord, AuditLog, Deliverable, DeliveryPlan, OperationalException, WorkEvent, WorkExtra, WorkPackage,
                        WorkPublication, WorkTask)
from crm.models.deliverables import OPEN_STATUSES
from crm.models.operations import WORK_EXCEPTIONS
from crm.models.work import ACTIVE, CATEGORY_LABELS

from . import ads
from . import services as svc

logger = logging.getLogger('crm.work')

UNTOUCHED = ('new', 'coordinator_review', 'ready', 'assigned')
FINISHED = ('approved', 'scheduled', 'delivered', 'cancelled')


def lead_days() -> int:
    return int(getattr(settings, 'CRM_STUDIO_LEAD_DAYS', 7))


# ---------------------------------------------------------------- making the month's work

def plan_work() -> int:
    """Create the studio tasks for promises due soon, for plan items that ask for it. Safe to run as often as you like."""
    today = india.today()
    due = (Deliverable.objects.filter(status__in=OPEN_STATUSES, plan__status='active', plan_item__auto_studio=True, plan_item__is_paused=False,
                                      plan_item__is_removed=False, due_date__gte=today, due_date__lte=today + timedelta(days=lead_days()),
                                      client__archived_at__isnull=True)
           .select_related('plan', 'plan__account_owner', 'assignee', 'client').order_by('due_date', 'id'))
    made = 0
    for d in due:
        if svc.studio_room_for(d) <= 0:
            continue
        if WorkEvent.objects.filter(task__deliverable=d, field='status', new_value='cancelled', actor__isnull=False).exists():
            continue                                     # a person cancelled it: do not bring it back behind their back
        owner = d.plan.account_owner
        try:
            tasks = svc.send_all_to_studio(d, owner, system=True)
        except Exception:
            logger.exception('Could not send deliverable %s to the studio', d.pk)
            continue
        made += len(tasks)
        for task in tasks:
            _give_to_planned_person(task, d)
    return made


def _give_to_planned_person(task, d):
    """If the plan already names a specialist who does this kind of work, hand it to them. Otherwise the coordinator assigns it."""
    person = d.assignee
    if person is None or not svc.assignees_for(task.category).filter(pk=person.pk).exists():
        return
    for by in svc.coordinators_for(task):
        if permissions.has_perm(by, svc.MODULE, 'assign') and svc.is_coordinator(by, task):
            try:
                svc.assign(task, person, by)
            except svc.WorkError:
                logger.info('Planned work %s was left unassigned', task.pk)
            return


# ---------------------------------------------------------------- keeping the studio in step with the plan

def sync_links(*, deliverable=None, plan=None) -> int:
    """Bring unfinished studio tasks in line with the monthly promise they came from. With no argument, checks all of them."""
    qs = (WorkTask.objects.filter(deliverable__isnull=False, archived_at__isnull=True).exclude(status__in=FINISHED)
          .select_related('deliverable', 'requirement', 'client', 'client__owner', 'assignee', 'coordinator'))
    if deliverable is not None:
        qs = qs.filter(deliverable_id=deliverable.pk)
    if plan is not None:
        qs = qs.filter(deliverable__plan_id=plan.pk)
    changed = 0
    for task in qs:
        d = task.deliverable
        if d.status in ('cancelled', 'skipped'):
            changed += _drop(task, d)
        elif d.is_open and task.client_deadline != d.due_date:
            changed += _move(task, d)
    return changed


def _drop(task, d) -> int:
    why = f'The monthly item was {d.get_status_display().lower()}.'
    if task.status in UNTOUCHED and not task.versions.filter(kind='edit').exists():
        with transaction.atomic():
            a = svc._lock(task)
            if a.status not in UNTOUCHED:
                return 0
            old, now = a.status, timezone.now()
            WorkTask.objects.filter(pk=a.pk).update(status='cancelled', status_changed_at=now)
            ev = svc._event(a.requirement, 'status', None, f'Cancelled automatically. {why}', task=a, visibility='client',
                            client_summary='This planned item is no longer needed.', field='status', old=old, new='cancelled', reason=why)
            audit.log('work.status', a, actor=None, changes={'from': old, 'to': 'cancelled', 'reason': why})
        svc._tell(([a.assignee] if a.assignee_id else []) + list(svc.coordinators_for(a)), None, f'{a.number} was cancelled', why, a, ev, 'work_cancelled')
        return 1
    # Work has started: a person decides what to do with it.
    return notify.notify(list(svc.coordinators_for(task)), f'{task.number}: the monthly item was {d.get_status_display().lower()}',
                         body=f'{task.client.display_name}. Work has already started, so nothing was changed. Finish it or cancel it.',
                         url=svc.url_for(task), event_type='work_promise_closed', level='warning', dedupe_key=f'dlclosed:{task.pk}:{d.status}')


def _move(task, d) -> int:
    with transaction.atomic():
        a = svc._lock(task)
        old_client, old_own = a.client_deadline, a.deadline
        # Our own deadline follows the promise unless the coordinator set it earlier on purpose.
        own = d.due_date if old_own is None or old_own == old_client or old_own > d.due_date else old_own
        if old_client == d.due_date and own == old_own:
            return 0
        WorkTask.objects.filter(pk=a.pk).update(client_deadline=d.due_date, deadline=own)
        text = f'The monthly item moved to {d.due_date:%d %b %Y}, so this moved with it.'
        ev = svc._event(a.requirement, 'deadline', None, text, task=a, visibility='internal', field='deadline', old=old_own or '', new=own, reason=d.reschedule_reason)
    svc._tell(([a.assignee] if a.assignee_id else []) + list(svc.coordinators_for(a)), None, f'New date for {a.number}', text, a, ev, 'work_deadline')
    return 1


def contract_renewed(old_contract, new_contract) -> int:
    return WorkPackage.objects.filter(contract=old_contract, is_active=True).update(contract=new_contract)


def contract_closed(contract) -> int:
    """The agreement ended: its packages stop applying. They stay on record."""
    n = 0
    for p in WorkPackage.objects.filter(contract=contract, is_active=True):
        p.is_active, p.ends_on = False, contract.terminated_on or contract.end_date or india.today()
        p.save(update_fields=['is_active', 'ends_on', 'updated_at'])
        audit.log('work.package', p, actor=None, changes={'active': False, 'reason': f'agreement {contract.status}'})
        n += 1
    return n


def run() -> int:
    return plan_work() + sync_links()


# ---------------------------------------------------------------- escalations

LATE_DAYS, VERY_LATE_DAYS = 2, 5
UNCLAIMED_HOURS, VERY_UNCLAIMED_HOURS = 24, 72
SILENT_DAYS = 7
EXTRA_DAYS = 3
AD_DAYS = 14
QUIET_AFTER_DISMISS_DAYS = 3


def _raise(kind, key, task, title, detail, severity, counts: dict):
    """One exception per problem. Supervisors hear about a new one; the owners hear when it turns critical."""
    counts[kind].add(key)
    recent = timezone.now() - timedelta(days=QUIET_AFTER_DISMISS_DAYS)
    if OperationalException.objects.filter(key=key, status='dismissed', resolved_at__gte=recent).exists():
        return 0                                              # a person just dismissed it with a reason: leave it for a few days
    before = OperationalException.objects.filter(key=key, status='open').values_list('severity', flat=True).first()
    owner = task.coordinator or (task.client.owner if task.client_id else None)
    owner = owner if owner and owner.is_active else None
    exc, created = ops.raise_open(kind, key, title=title, detail=detail, client=task.client, owner=owner, severity=severity, url=svc.url_for(task))
    supervisors = list(svc.users_with_role('studio_supervisor'))
    told = [owner] if owner else []
    if created:
        notify.notify(supervisors, title, body=detail, url=svc.url_for(task), event_type='work_escalation', level='warning', dedupe_key=f'excsup:{exc.pk}')
        told += supervisors
    elif severity == 'critical' and before and before != 'critical':
        owners = list(notify.owners())
        notify.notify(owners + supervisors, f'Now critical: {title}', body=detail, url=svc.url_for(task), event_type='work_escalation', level='critical',
                      dedupe_key=f'exccrit:{exc.pk}')
        told += owners + supervisors
    else:
        return 0
    names = ', '.join(dict.fromkeys(svc.name_of(u) for u in told)) or 'nobody'
    svc._event(task.requirement, 'escalation', None, f'Escalated: {title}. Told: {names}.', task=task, visibility='internal', new=severity)
    return 1


def escalate() -> int:
    """Raise what is stuck, raise it higher when it gets worse, and close the ones that are sorted."""
    now, today = timezone.now(), india.today()
    keys = {k: set() for k in WORK_EXCEPTIONS}
    n = 0
    tasks = (WorkTask.objects.filter(archived_at__isnull=True, requirement__submitted_at__isnull=False)
             .select_related('client', 'client__owner', 'coordinator', 'assignee', 'requirement'))
    for a in tasks.filter(status__in=ACTIVE, deadline__lte=today - timedelta(days=LATE_DAYS)):
        days = (today - a.deadline).days
        n += _raise('work_late', f'work_late:{a.pk}', a, f'{a.number} ({a.client_name}) is late' if not a.client_id else f'{a.number} for {a.client.display_name} is late',
                    f'Due {a.deadline:%d %b}. {a.get_status_display()}. {"With " + svc.name_of(a.assignee) if a.assignee else "Not assigned"}.',
                    'critical' if days >= VERY_LATE_DAYS else 'warning', keys)
    for a in tasks.filter(status__in=('new', 'coordinator_review', 'ready'), assignee__isnull=True, created_at__lte=now - timedelta(hours=UNCLAIMED_HOURS)):
        n += _raise('work_unassigned', f'work_unassigned:{a.pk}', a, f'{a.number} ({a.client_name}) has nobody on it' if not a.client_id else f'{a.number} for {a.client.display_name} has nobody on it',
                    f'Received {timezone.localtime(a.created_at):%d %b}. {CATEGORY_LABELS[a.category]}.',
                    'critical' if a.created_at <= now - timedelta(hours=VERY_UNCLAIMED_HOURS) else 'warning', keys)
    for a in tasks.filter(status='client_review', client_wait_since__lte=now - timedelta(days=SILENT_DAYS)):
        n += _raise('work_client_silent', f'work_client_silent:{a.pk}', a, f'{a.client.display_name} has not answered on {a.number}',
                    f'Sent for review on {timezone.localtime(a.client_wait_since):%d %b}.', 'warning', keys)
    for x in (WorkExtra.objects.filter(status='pending', created_at__lte=now - timedelta(days=EXTRA_DAYS), task__archived_at__isnull=True)
              .select_related('task', 'task__client', 'task__client__owner', 'task__coordinator', 'task__requirement')):
        n += _raise('work_extra_open', f'work_extra_open:{x.pk}', x.task, f'Decide the extra on {x.task.number} for {x.task.client.display_name}',
                    x.detail, 'warning', keys)
    cutoff = now - timedelta(days=AD_DAYS)
    for ad in (AdRecord.objects.filter(status='live', task__archived_at__isnull=True, went_live_at__lte=cutoff)
               .exclude(checkins__created_at__gt=cutoff)
               .select_related('task', 'task__client', 'task__client__owner', 'task__coordinator', 'task__requirement')):
        n += _raise('ad_unattended', f'ad_unattended:{ad.pk}', ad.task, f'Nobody has checked "{ad.name}" for {ad.task.client.display_name}',
                    f'Live, with no check-in for {AD_DAYS} days.', 'warning', keys)
    for kind, still in keys.items():
        ops.reconcile(kind, still, 'The problem cleared.')
    return n


def task_of(exc) -> WorkTask | None:
    kind, _, pk = exc.key.partition(':')
    if not pk.isdigit():
        return None
    if kind == 'work_extra_open':
        x = WorkExtra.objects.select_related('task').filter(pk=pk).first()
        return x.task if x else None
    if kind == 'ad_unattended':
        ad = AdRecord.objects.select_related('task').filter(pk=pk).first()
        return ad.task if ad else None
    return WorkTask.objects.filter(pk=pk).first()


def escalations_for(user) -> list[dict]:
    """Open escalations on work this person may see, the worst and oldest first, each with what has been done about it."""
    visible = set(svc.tasks_for(user).values_list('pk', flat=True))
    rows = []
    for exc in OperationalException.objects.filter(status='open', kind__in=WORK_EXCEPTIONS).select_related('client', 'owner'):
        task = task_of(exc)
        if task is None or task.pk not in visible:
            continue
        notes = list(task.events.filter(kind='escalation_note', created_at__gte=exc.created_at).order_by('-id')[:5])
        rows.append({'exc': exc, 'task': task, 'notes': notes})
    rows.sort(key=lambda r: (r['exc'].severity != 'critical', r['exc'].created_at))
    return rows


def record_action(exc, actor, text: str):
    """Write down what was done about an escalation. It stays on the task's record; the escalation closes only when the problem does."""
    text = (text or '').strip()
    if len(text) < 5:
        raise svc.WorkError('Say what you did, in a few words.')
    task = task_of(exc)
    if task is None or exc.status != 'open':
        raise svc.WorkError('This is already closed.')
    task = WorkTask.objects.select_related('client', 'client__owner', 'requirement').get(pk=task.pk)
    if not svc.actor_kinds(actor, task) & {'C', 'S'}:
        permissions.denied(actor, svc.MODULE, 'approve', detail=f'escalation on {task}')
    svc._event(task.requirement, 'escalation_note', actor, f'{svc.name_of(actor)} on the escalation: {text}', task=task, visibility='internal', reason=text)
    audit.log('work.escalation_note', task, actor=actor, reason=text)


# ---------------------------------------------------------------- the client's monthly report

def _bounds(period):
    start = period.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    return timezone.make_aware(datetime.combine(start, time.min)), timezone.make_aware(datetime.combine(end, time.min))


def studio_month(client, period) -> dict | None:
    """What the studio did for a client in a month. Only things the client may see: no budgets, advice or notes. None if nothing."""
    start, end = _bounds(period)
    tasks = WorkTask.objects.filter(client=client, archived_at__isnull=True, requirement__submitted_at__isnull=False).exclude(category='meeting')
    received = list(tasks.filter(created_at__gte=start, created_at__lt=end))
    delivered = list(tasks.filter(status='delivered', status_changed_at__gte=start, status_changed_at__lt=end).order_by('status_changed_at'))
    revisions = WorkEvent.objects.filter(task__client=client, kind__in=('status', 'intervention'), new_value='revision_requested',
                                         created_at__gte=start, created_at__lt=end).count()
    published = list(WorkPublication.objects.filter(task__client=client, status='published', published_at__gte=start, published_at__lt=end)
                     .select_related('task').order_by('published_at'))
    running = []
    for ad in (AdRecord.objects.filter(task__client=client, went_live_at__lt=end).exclude(status='draft')
               .select_related('task').prefetch_related('checkins').order_by('id')):
        in_month = [c for c in ad.checkins.all() if c.created_at < end]
        if ad.status == 'ended' and not any(c.created_at >= start for c in in_month) and ad.updated_at < start:
            continue
        latest = in_month[0] if in_month else None
        running.append({'ad': ad, 'result': latest.get_results_display() if latest else ''})
    if not (received or delivered or published or running or revisions):
        return None
    by_kind: dict[str, dict] = {}
    for label, rows in (('received', received), ('delivered', delivered)):
        for t in rows:
            by_kind.setdefault(t.category, {'label': CATEGORY_LABELS[t.category], 'received': 0, 'delivered': 0})[label] += 1
    return {'received': len(received), 'delivered': len(delivered), 'revisions': revisions, 'by_kind': list(by_kind.values()),
            'items': delivered, 'published': published, 'ads': running}


def studio_month_lines(client, period) -> list[str]:
    """The same, as plain lines for the email."""
    m = studio_month(client, period)
    if m is None:
        return []
    lines = ['', 'Studio work this month:', f'- Requests received: {m["received"]}. Delivered: {m["delivered"]}. Rounds of changes: {m["revisions"]}.']
    lines += [f'    {t.title} (delivered {timezone.localtime(t.status_changed_at):%d %b})' for t in m['items'][:40]]
    if m['published']:
        lines.append('Published:')
        lines += [f'- {timezone.localtime(p.published_at):%d %b}, {p.get_channel_display()}: {p.task.title}' + (f' {p.url}' if p.url else '') for p in m['published']]
    if m['ads']:
        lines.append('Ads:')
        lines += [f'- {r["ad"].name} ({r["ad"].get_platform_display()}): {r["ad"].get_status_display().lower()}' + (f'. {r["result"]}.' if r['result'] else '') for r in m['ads']]
    return lines


REPORT_UNTIL_DAY = 7


def report_reminders() -> int:
    """In the first week of a month, remind each account owner to send last month's summary, until it has been sent."""
    today = india.today()
    if today.day > REPORT_UNTIL_DAY:
        return 0
    this_month = today.replace(day=1)
    period = (this_month - timedelta(days=1)).replace(day=1)
    start, _ = _bounds(this_month)
    sent = set(AuditLog.objects.filter(action='deliverables.summary_sent', created_at__gte=start).values_list('object_id', flat=True))
    made, seen = 0, set()
    for plan in DeliveryPlan.objects.filter(status='active', effective_from__lt=this_month).select_related('client', 'account_owner'):
        c = plan.client
        if c.pk in seen or str(c.pk) in sent or c.archived_at:
            continue
        seen.add(c.pk)
        made += notify.notify([plan.account_owner], f'Send {c.display_name} their {period:%B} summary', body='Check it, then email it from the same page.',
                              url=reverse('crm:client_deliverables', args=[c.pk]) + f'?month={period.isoformat()}', event_type='client_report_due',
                              dedupe_key=f'report:{c.pk}:{period:%Y%m}')
    return made
