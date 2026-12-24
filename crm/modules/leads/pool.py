"""The legacy backlog: old leads that nobody can clear in a day.

They stay with their owner, nothing is lost, but they live in their own pool. A lead in the legacy pool is left out of the
daily workload, the end-of-day sign-off, the open-lead limit, the overdue escalations and the performance counts. Every working
day a small batch per person (a company setting) is released into the active pool with a follow-up for today, so the backlog
shrinks steadily instead of drowning the day."""
from __future__ import annotations

from datetime import datetime, time, timedelta

from django.db import transaction
from django.db.models import Count
from django.urls import reverse
from django.utils import timezone

from crm.core import audit, india, notify
from crm.models import CompanySettings, FollowUp, Lead, LeadActivity
from crm.models.leads import OPEN_STAGES

from . import services as svc


def legacy_candidates(older_than_days: int = 7):
    """Open leads in the active pool whose next follow-up date passed more than this many days ago."""
    cutoff = timezone.now() - timedelta(days=older_than_days)
    return Lead.objects.filter(work_pool='active', stage__in=OPEN_STAGES, archived_at__isnull=True,
                               next_follow_up_at__lt=cutoff, owner__isnull=False)


def summary(qs) -> dict:
    by_owner = {(r['owner__first_name'] + ' ' + r['owner__last_name']).strip() or r['owner__username']: r['n']
                for r in qs.values('owner__first_name', 'owner__last_name', 'owner__username').annotate(n=Count('id'))}
    return {'total': qs.count(), 'by_owner': dict(sorted(by_owner.items(), key=lambda kv: -kv[1])),
            'by_stage': dict(qs.values_list('stage').annotate(n=Count('id')))}


def move_to_legacy(qs, actor=None, reason: str = 'Old backlog moved to the legacy pool') -> int:
    """Move leads into the legacy pool. Returns how many moved. Nothing else about the leads changes."""
    ids = list(qs.values_list('id', flat=True))
    moved = 0
    for lead_id in ids:
        with transaction.atomic():
            lead = Lead.objects.select_for_update().get(pk=lead_id)
            if lead.work_pool == 'legacy' or lead.archived_at:
                continue
            lead.work_pool = 'legacy'
            svc._save(lead, actor, ['work_pool'])
            LeadActivity.objects.create(lead=lead, kind='system', summary=reason, actor=actor,
                                        metadata={'work_pool': 'legacy'}, source_label='legacy_pool')
            moved += 1
    if moved:
        audit.log('lead.legacy_pool_moved', actor=actor, changes={'moved': moved}, reason=reason, object_type='lead')
    return moved


def _release_slot(now):
    """When a released lead is due today: 10:30 or half an hour from now, whichever is later. None when it is too late today."""
    company = CompanySettings.get()
    local = timezone.localtime(now)
    slot = timezone.make_aware(datetime.combine(local.date(), time(10, 30)))
    due = max(slot, now + timedelta(minutes=30))
    if timezone.localtime(due).hour >= company.work_end_hour:
        return None
    return due


def released_today(owner_id) -> int:
    start = timezone.make_aware(datetime.combine(india.today(), time.min))
    return LeadActivity.objects.filter(lead__owner_id=owner_id, source_label='legacy_release', created_at__gte=start).count()


def release_batch(owner, quota: int | None = None, now=None) -> int:
    """Release up to `quota` legacy leads of this person into today's work, hottest first. Returns how many."""
    now = now or timezone.now()
    quota = CompanySettings.get().legacy_daily_quota if quota is None else quota
    room = quota - released_today(owner.pk)
    due = _release_slot(now)
    if room <= 0 or due is None:
        return 0
    pick = list(Lead.objects.filter(work_pool='legacy', owner=owner, stage__in=OPEN_STAGES, archived_at__isnull=True)
                .order_by('-value', '-created_at')[:room])
    for lead in pick:
        with transaction.atomic():
            lead = Lead.objects.select_for_update().get(pk=lead.pk)
            lead.work_pool = 'active'
            pending = list(lead.follow_ups.filter(status='pending').order_by('due_at'))
            if pending:
                first, rest = pending[0], pending[1:]
                first.due_at, first.reminded_at, first.escalation_level = due, None, 0
                first.save(update_fields=['due_at', 'reminded_at', 'escalation_level'])
                for extra in rest:
                    if extra.due_at < now:
                        extra.status, extra.outcome, extra.completed_at = 'cancelled', 'Replaced when the lead left the legacy pool', now
                        extra.save(update_fields=['status', 'outcome', 'completed_at'])
            else:
                FollowUp.objects.create(lead=lead, kind='call', due_at=due, assignee=owner, purpose='From the legacy backlog')
            svc.sync_next_action(lead)
            lead.stale_alert_level = 0
            svc._save(lead, None, ['work_pool', 'next_follow_up_at', 'next_action', 'stale_alert_level'])
            LeadActivity.objects.create(lead=lead, kind='system', summary='Released from the legacy backlog into today\'s work',
                                        metadata={'work_pool': 'active'}, source_label='legacy_release')
    return len(pick)


def release_all(quota: int | None = None, now=None) -> dict:
    """The daily job: every salesperson who has legacy leads gets their batch. Only people who are not on leave."""
    from django.contrib.auth import get_user_model
    User = get_user_model()
    out = {}
    owners = User.objects.filter(is_active=True, id__in=Lead.objects.filter(work_pool='legacy', archived_at__isnull=True)
                                 .values('owner_id'))
    for user in owners:
        profile = getattr(user, 'crm_profile', None)
        if profile and (not profile.is_available or (profile.unavailable_until and profile.unavailable_until >= india.today())):
            continue
        n = release_batch(user, quota, now)
        if n:
            out[user.pk] = n
            notify.notify([user], f'{n} older leads added to today\'s work',
                          body='They come from the old backlog. Call them or move them forward.', url=reverse('crm:my_day'),
                          event_type='legacy_release', dedupe_key=f'legacy:{user.pk}:{india.today().isoformat()}')
    return out
