"""A client's package: how much work of each kind their agreement covers, and what happens when work goes past it.

Rules, kept deliberately gentle:

* A client with **no package at all** is never checked. Nothing is flagged until someone sets one up.
* Once a client has a package, a new request is checked against it: a kind of work the package does not cover, or more requests in
  a month than the allowance, is raised as an **extra**. A revision past the included rounds is raised the same way.
* An extra never blocks the client or the team. It goes to the coordinator and supervisor, who decide it is a chargeable extra or
  done at no charge. Nothing is billed from here; the decision is the record the invoice is made from."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from crm.core import audit, india, permissions
from crm.models import WorkExtra, WorkPackage, WorkTask
from crm.models.work import CATEGORY_LABELS, EXTRA_LABELS, EXTRA_STATE_LABELS

from . import services as svc

MODULE = 'studio'


# ---------------------------------------------------------------- reading a package

def packages_of(client):
    return WorkPackage.objects.filter(client=client, is_active=True)


def package_for(client, category: str, on: date | None = None) -> WorkPackage | None:
    """The package that covers this kind of work for this client on this day, if any."""
    on = on or india.today()
    return (packages_of(client).filter(category=category).filter(Q(starts_on__isnull=True) | Q(starts_on__lte=on))
            .filter(Q(ends_on__isnull=True) | Q(ends_on__gte=on)).first())


def has_any(client) -> bool:
    return packages_of(client).exists()


def _month_bounds(on: date) -> tuple:
    start = on.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    make = lambda d: timezone.make_aware(datetime.combine(d, time.min))  # noqa: E731
    return make(start), make(end)


def month_tasks(client, category: str, on: date):
    """The requests that count against a month's allowance: not removed, not cancelled."""
    start, end = _month_bounds(on)
    return (WorkTask.objects.filter(client=client, category=category, created_at__gte=start, created_at__lt=end,
                                    archived_at__isnull=True).exclude(status='cancelled'))


def usage(package: WorkPackage, on: date | None = None) -> dict:
    """How much of this month's allowance is used. `limit` is 0 for no limit."""
    on = on or india.today()
    used = month_tasks(package.client, package.category, on).count()
    limit = package.monthly_quantity
    return {'used': used, 'limit': limit, 'left': max(0, limit - used) if limit else None,
            'over': max(0, used - limit) if limit else 0, 'percent': min(100, int(used * 100 / limit)) if limit else 0}


def revisions_left(task) -> int | None:
    """Rounds of changes still included for a task. None means unlimited or no package."""
    pkg = package_for(task.client, task.category, timezone.localtime(task.created_at).date())
    if pkg is None or pkg.revisions_included is None:
        return None
    return max(0, pkg.revisions_included - task.revision_count)


# ---------------------------------------------------------------- raising extras

def _raise(task, kind: str, detail: str, sequence: int = 0) -> WorkExtra | None:
    extra, made = WorkExtra.objects.get_or_create(task=task, kind=kind, sequence=sequence, defaults={'detail': detail[:300]})
    if not made:
        return None
    ev = svc._event(task.requirement, 'extra', None, f'Outside the package: {detail}', task=task, visibility='internal', field='extra',
                    new=kind, reason=detail)
    audit.log('work.extra', task, actor=None, changes={'kind': kind, 'detail': detail})
    extra._event = ev
    return extra


def _tell_team(task, extras: list, summary: str):
    if not extras:
        return
    supervisors = list(svc.users_with_role('studio_supervisor'))
    people = list(svc.coordinators_for(task))
    known = {p.pk for p in people}
    people += [u for u in supervisors if u.pk not in known]
    svc._tell(people, None, f'Outside the package: {task.client.display_name}', summary, task, extras[0]._event, 'work_extra', level='warning')


def check_new(tasks, *, notify: bool = True) -> list[WorkExtra]:
    """Check newly sent requests against the client's package. Safe to call twice: an extra is only raised once."""
    raised = []
    for task in tasks:
        if task.deliverable_id and task.deliverable.plan_item_id:
            continue                             # counted against the monthly plan: inside the agreement
        on = timezone.localtime(task.created_at).date()
        label = CATEGORY_LABELS.get(task.category, task.category)
        allowance = svc.plan_allowance(task.client, task.category, on)
        if allowance is not None:                # the agreement's plan sets this month's limit, and it is used up
            e = _raise(task, 'quota', f'Past the {allowance["month"]} plan: all {allowance["limit"]} included for {label} are used.')
            if e is not None:
                raised.append(e)
            continue
        if not has_any(task.client):
            continue
        pkg = package_for(task.client, task.category, on)
        if pkg is None:
            e = _raise(task, 'no_package', f'{label} is not part of this client\'s package.')
        elif pkg.monthly_quantity:
            position = month_tasks(task.client, task.category, on).filter(pk__lte=task.pk).count()
            e = _raise(task, 'quota', f'Request {position} of {pkg.monthly_quantity} included this month for {label}.') if position > pkg.monthly_quantity else None
        else:
            e = None
        if e is not None:
            raised.append(e)
    if notify and raised:
        first = raised[0].task
        n = len(raised)
        summary = (f'{first.number}: {raised[0].detail}' if n == 1
                   else f'{n} requests are outside the package ({first.number} and {n - 1} more). Open each one to decide.')
        _tell_team(first, raised, summary)
    return raised


def check_revision(task) -> WorkExtra | None:
    """Called when a revision is asked for. The client is never refused; the coordinator is told it is past the included rounds."""
    pkg = package_for(task.client, task.category, timezone.localtime(task.created_at).date())
    if pkg is None or pkg.revisions_included is None or task.revision_count <= pkg.revisions_included:
        return None
    n = task.revision_count
    extra = _raise(task, 'revision', f'Revision {n}; the package includes {pkg.revisions_included}.', sequence=n)
    if extra is not None:
        _tell_team(task, [extra], f'{task.number}: {extra.detail}')
    return extra


# ---------------------------------------------------------------- deciding them

def can_decide(user, task) -> bool:
    return bool(svc.actor_kinds(user, task) & {'C', 'S'})


def decide(extra: WorkExtra, actor, decision: str, note: str = '') -> WorkExtra:
    """A coordinator or supervisor says whether this is a chargeable extra or done at no charge."""
    if decision not in ('chargeable', 'included'):
        raise svc.WorkError('Choose whether this is a chargeable extra or done at no charge.')
    note = (note or '').strip()
    with transaction.atomic():
        e = WorkExtra.objects.select_for_update(of=('self',)).select_related('task', 'task__client', 'task__requirement').get(pk=extra.pk)
        if not can_decide(actor, e.task):
            permissions.denied(actor, MODULE, 'approve', detail=f'decide extra on {e.task}')
        if e.status == decision:
            return e
        old = e.status
        e.status, e.decided_by, e.decided_at, e.decision_note = decision, actor, timezone.now(), note[:300]
        e.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_note'])
        svc._event(e.task.requirement, 'extra_decision', actor,
                   f'{svc.name_of(actor)} decided: {EXTRA_STATE_LABELS[decision].lower()} ({EXTRA_LABELS[e.kind].lower()}).' + (f' {note}' if note else ''),
                   task=e.task, visibility='internal', field='extra', old=old, new=decision, reason=note)
        audit.log('work.extra_decided', e.task, actor=actor, changes={'kind': e.kind, 'decision': decision})
    return e


def pending_for(user):
    """Extras waiting for a decision on work this person can see and may decide."""
    if permissions.is_client(user):
        return WorkExtra.objects.none()
    ids = svc.tasks_for(user).values('pk')
    return (WorkExtra.objects.filter(status='pending', task__in=ids, task__archived_at__isnull=True)
            .select_related('task', 'task__client').order_by('-id'))


# ---------------------------------------------------------------- the package pages

def save_package(*, actor, client, category: str, title: str = '', monthly_quantity=0, revisions_included=None, unlimited_revisions=False,
                 starts_on=None, ends_on=None, note: str = '', package: WorkPackage | None = None, is_active: bool = True, contract=None) -> WorkPackage:
    if not permissions.has_perm(actor, MODULE, 'configure'):
        permissions.denied(actor, MODULE, 'configure', detail='package')
    if category not in CATEGORY_LABELS:
        raise svc.WorkError('Choose what kind of work the package covers.')
    try:
        monthly = max(0, int(monthly_quantity or 0))
        rev = None if unlimited_revisions else max(0, int(revisions_included if revisions_included not in (None, '') else 2))
    except (TypeError, ValueError):
        raise svc.WorkError('Use whole numbers for the allowance and the revisions.') from None
    if monthly > 5000 or (rev is not None and rev > 50):
        raise svc.WorkError('That number is too large. Check it and try again.')
    if starts_on and ends_on and ends_on < starts_on:
        raise svc.WorkError('The end date is before the start date.')
    with transaction.atomic():
        if package is None:
            package = WorkPackage(client=client, category=category, created_by=actor)
        elif package.client_id != client.pk:
            raise svc.WorkError('That package belongs to another client.')
        if is_active and WorkPackage.objects.filter(client=client, category=category, is_active=True).exclude(pk=package.pk).exists():
            raise svc.WorkError('This client already has an active package for that kind of work. Change that one instead.')
        package.category, package.title, package.monthly_quantity, package.revisions_included = category, title.strip()[:120], monthly, rev
        package.starts_on, package.ends_on, package.note, package.is_active, package.updated_by = starts_on, ends_on, note.strip()[:300], is_active, actor
        if contract is not None and contract.client_id != client.pk:
            raise svc.WorkError('That agreement belongs to another client.')
        package.contract = contract
        package.save()
        audit.log('work.package', package, actor=actor, changes={'client': str(client), 'category': category, 'monthly': monthly,
                                                                  'revisions': rev, 'active': is_active})
    return package
