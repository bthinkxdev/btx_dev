"""Ads and campaigns: a record of what is running for a client, and regular check-ins on how it is doing.

Performance is never typed as numbers. A check-in picks from short dropdowns (results against target, cost against plan, reach, and what to
do next), so it takes seconds on a phone and the same words mean the same thing for every client. Check-ins are only added, never changed.
The client sees where their ad runs, whether it is live and how results compare with target. The budget, the recommendation and the team's
notes stay inside the team."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from crm.core import audit, india, permissions
from crm.models import AdCheckin, AdRecord
from crm.models.work import (AD_BAD, AD_BUDGETS, AD_COSTS, AD_OBJECTIVES, AD_PLATFORMS, AD_REACH, AD_RESULTS, AD_STATES, AD_VERDICTS)

from . import briefs
from . import services as svc

CATEGORIES = ('advertisement', 'campaign')
AD_PLATFORMS, AD_OBJECTIVES, AD_BUDGETS, AD_RESULTS, AD_COSTS, AD_REACH, AD_VERDICTS = (
    AD_PLATFORMS, AD_OBJECTIVES, AD_BUDGETS, AD_RESULTS, AD_COSTS, AD_REACH, AD_VERDICTS)
LABELS = {k: dict(v) for k, v in (('platform', AD_PLATFORMS), ('objective', AD_OBJECTIVES), ('status', AD_STATES), ('results', AD_RESULTS),
                                    ('cost', AD_COSTS), ('reach', AD_REACH), ('verdict', AD_VERDICTS), ('budget_type', AD_BUDGETS))}
# Where an ad may go from each state.
MOVES = {'draft': {'live', 'ended'}, 'live': {'paused', 'ended'}, 'paused': {'live', 'ended'}, 'ended': set()}
STALE_DAYS = 7
MAX_BUDGET = Decimal('100000000')


def applies(task) -> bool:
    return task.category in CATEGORIES


def can_manage(user, task) -> bool:
    """The coordinator, the supervisor and the ads expert on the task. Clients and everyone else only read."""
    return applies(task) and bool(svc.actor_kinds(user, task) & {'C', 'E', 'S'})


def _lock_ad(ad):
    return AdRecord.objects.select_for_update().select_related('task', 'task__client', 'task__requirement').get(pk=ad.pk)


def _need_manage(actor, task):
    if not can_manage(actor, task):
        permissions.denied(actor, svc.MODULE, 'edit', detail=f'ad record on {task}')
    if task.archived_at:
        raise svc.WorkError('This was removed. Restore it first.')


def _choice(value, labels: dict, what: str) -> str:
    if value not in labels:
        raise svc.WorkError(f'Choose {what}.')
    return value


def create(task, actor, *, name: str, platform: str, objective: str, budget='0', budget_type: str = 'total', starts_on=None, ends_on=None,
           audience: str = '', manager_url: str = '', note: str = '') -> AdRecord:
    name = (name or '').strip()
    if not name:
        raise svc.WorkError('Give the ad or campaign a name.')
    _choice(platform, LABELS['platform'], 'the platform')
    _choice(objective, LABELS['objective'], 'what it is for')
    _choice(budget_type, LABELS['budget_type'], 'whether the budget is a day or in total')
    try:
        amount = Decimal(str(budget or '0').replace(',', '').strip() or '0')
    except InvalidOperation:
        raise svc.WorkError('Enter the budget as a number.') from None
    if amount < 0 or amount > MAX_BUDGET:
        raise svc.WorkError('That budget is not possible. Check it and try again.')
    if starts_on and ends_on and ends_on < starts_on:
        raise svc.WorkError('The end date is before the start date.')
    manager_url = (manager_url or '').strip()
    if manager_url and not briefs.valid_url(manager_url):
        raise svc.WorkError('That link does not look right. Paste the full web address, starting with https://')
    with transaction.atomic():
        a = svc._lock(task)
        _need_manage(actor, a)
        ad = AdRecord.objects.create(task=a, name=name[:200], platform=platform, objective=objective, budget=amount.quantize(Decimal('0.01')),
                                     budget_type=budget_type, starts_on=starts_on, ends_on=ends_on, audience=(audience or '').strip()[:300],
                                     manager_url=manager_url[:500], note=(note or '').strip()[:300], created_by=actor)
        svc._event(a.requirement, 'ad', actor, f'{svc.name_of(actor)} added the ad "{ad.name}" ({ad.get_platform_display()}).', task=a, visibility='internal',
                   new=ad.name)
        audit.log('work.ad_created', a, actor=actor, changes={'name': ad.name, 'platform': platform, 'budget': str(ad.budget)})
    return ad


def set_status(ad, actor, to: str, reason: str = '') -> AdRecord:
    reason = (reason or '').strip()
    with transaction.atomic():
        d = _lock_ad(ad)
        _need_manage(actor, d.task)
        frm = d.status
        if to not in MOVES.get(frm, set()):
            raise svc.WorkError(f'An ad that is "{LABELS["status"][frm].lower()}" cannot be set to "{LABELS["status"].get(to, to).lower()}".')
        if to in ('paused', 'ended') and len(reason) < 3:
            raise svc.WorkError('Say why, in a few words, so everyone can see.')
        d.status = to
        fields = ['status', 'updated_at']
        if to == 'live' and d.went_live_at is None:
            d.went_live_at = timezone.now()
            fields.append('went_live_at')
        d.save(update_fields=fields)
        mine = f'{svc.name_of(actor)} set "{d.name}" to {LABELS["status"][to].lower()}.' + (f' {reason}' if reason else '')
        client_text = {'live': f'Your ad "{d.name}" is now live.', 'paused': f'Your ad "{d.name}" was paused.', 'ended': f'Your ad "{d.name}" has ended.'}.get(to, '')
        ev = svc._event(d.task.requirement, 'ad_status', actor, mine, task=d.task, visibility='client' if client_text else 'internal', client_summary=client_text,
                        field='ad', old=frm, new=to, reason=reason)
        audit.log('work.ad_status', d.task, actor=actor, changes={'ad': d.name, 'from': frm, 'to': to})
        if to == 'live':
            svc._tell(svc.client_users(d.task.client), actor, f'Your ad is live: {d.name}', d.get_platform_display(), d.task, ev, 'work_ad_live')
    return d


def check_in(ad, actor, *, results: str, cost: str, reach: str, verdict: str, note: str = '') -> AdCheckin:
    _choice(results, LABELS['results'], 'how the results compare with the target')
    _choice(cost, LABELS['cost'], 'how the cost compares with the plan')
    _choice(reach, LABELS['reach'], 'how many people it reached')
    _choice(verdict, LABELS['verdict'], 'what to do next')
    with transaction.atomic():
        d = _lock_ad(ad)
        _need_manage(actor, d.task)
        if d.status == 'draft':
            raise svc.WorkError('Check in once the ad is live.')
        c = AdCheckin.objects.create(ad=d, results=results, cost=cost, reach=reach, verdict=verdict, note=(note or '').strip()[:300], checked_by=actor)
        ev = svc._event(d.task.requirement, 'ad_checkin', actor,
                        f'{svc.name_of(actor)} checked "{d.name}": results {LABELS["results"][results].lower()}, cost {LABELS["cost"][cost].lower()}. Next: {LABELS["verdict"][verdict].lower()}.',
                        task=d.task, visibility='internal', field='ad', new=verdict, reason=note or '')
        audit.log('work.ad_checkin', d.task, actor=actor, changes={'ad': d.name, 'results': results, 'cost': cost, 'verdict': verdict})
        if verdict in ('pause', 'stop') or results in AD_BAD:
            people = list(svc.coordinators_for(d.task)) + list(svc.users_with_role('studio_supervisor'))
            svc._tell(people, actor, f'Ad needs attention: {d.name}', f'{d.task.client.display_name}. Results are {LABELS["results"][results].lower()}. Next: {LABELS["verdict"][verdict].lower()}.',
                      d.task, ev, 'work_ad_attention', level='warning')
    return c


# ---------------------------------------------------------------- reading it back

def for_task(user, task) -> list[dict]:
    """The task's ads, each with its latest check-in. A client gets the plain version: no budget, no recommendation, no notes."""
    client = permissions.is_client(user)
    rows = []
    for ad in task.ad_records.prefetch_related('checkins'):
        checkins = list(ad.checkins.all())
        rows.append({'ad': ad, 'latest': checkins[0] if checkins else None, 'history': [] if client else checkins[:12], 'moves': [] if client else sorted(MOVES[ad.status])})
    return rows


def live_ads_for(user):
    return AdRecord.objects.filter(task__in=svc.tasks_for(user).filter(archived_at__isnull=True), status='live')


def needing_check(user):
    """Live ads nobody has looked at for a week (or ever, a week after going live)."""
    from django.db.models import Max, Q
    cutoff = timezone.now() - timedelta(days=STALE_DAYS)
    return (live_ads_for(user).annotate(last=Max('checkins__created_at')).filter(Q(last__lt=cutoff) | Q(last__isnull=True, went_live_at__lt=cutoff)))


def below_target(user) -> list[AdRecord]:
    """Live ads whose latest check-in says results are below target."""
    out = []
    for ad in live_ads_for(user).prefetch_related('checkins'):
        checkins = list(ad.checkins.all())
        if checkins and checkins[0].is_bad:
            out.append(ad)
    return out


def remind() -> int:
    """Once a week, remind the people on a task about live ads that have not been checked. Safe to run daily: the key names the week."""
    from crm.core import notify
    made = 0
    cutoff = timezone.now() - timedelta(days=STALE_DAYS)
    from django.db.models import Max, Q
    stale = (AdRecord.objects.filter(status='live', task__archived_at__isnull=True)
             .annotate(last=Max('checkins__created_at')).filter(Q(last__lt=cutoff) | Q(last__isnull=True, went_live_at__lt=cutoff))
             .select_related('task', 'task__client', 'task__assignee', 'task__coordinator', 'task__client__owner'))
    week = india.today().isocalendar()
    for ad in stale:
        people = ([ad.task.assignee] if ad.task.assignee_id else []) + list(svc.coordinators_for(ad.task))
        made += notify.notify(people, f'Check in on "{ad.name}"', body=f'{ad.task.client.display_name}. No check-in for a week.', url=svc.url_for(ad.task),
                              event_type='work_ad_checkin_due', dedupe_key=f'adcheck:{ad.pk}:{week[0]}{week[1]}')
    return made
