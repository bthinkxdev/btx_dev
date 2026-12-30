"""Parked leads: the ones not worth a salesperson's daily attention (never reached, gone quiet, the old backlog).

They stay with their owner, nothing is lost, but they live in their own pool (`work_pool='legacy'`), left out of the daily
workload, the end-of-day sign-off, the open-lead limit, the overdue escalations and the performance counts.

The daily review brings them back one decision at a time. Each working day a fixed number per person (a company setting) is
offered on My Day, Robotic before Inactive, never-reviewed first. For each one the owner decides:
  work it   - it joins the daily list with the next step they choose;
  put back  - it stays parked and is not offered again for a while (three put-backs in a row move a Robotic lead to Inactive);
  close     - it is marked lost with a reason.
Offers not decided that day are marked 'not reviewed' for that day and come back first on the next working day, on top of
the new batch, until each one gets a decision."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from django.db import transaction
from django.db.models import Case, Count, Exists, F, IntegerField, Max, Min, OuterRef, Subquery, When
from django.urls import reverse
from django.utils import timezone

from crm.core import audit, india, notify, permissions
from crm.models import CompanySettings, Lead, LeadActivity, LeadTag, ParkedReview
from crm.models.leads import INACTIVE_TAG, OPEN_STAGES, ROBOTIC_TAG

from . import services as svc

PUT_BACKS_BEFORE_INACTIVE = 3
CLOSE_REASONS = [('no_response', 'No response'), ('not_ready', 'Not ready / timing'), ('no_budget', 'No budget'),
                 ('competitor', 'Chose a competitor'), ('invalid', 'Invalid or wrong number'), ('other', 'Other')]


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


def move_to_legacy(qs, actor=None, reason: str = 'Moved off the daily list (parked)') -> int:
    """Park leads. Returns how many moved. Nothing else about the leads changes."""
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


def _tag(name: str) -> LeadTag:
    return LeadTag.objects.get_or_create(name=name, defaults={'color': 'purple' if name == ROBOTIC_TAG else 'grey'})[0]


# ---------------------------------------------------------------- the daily review

def _expire(before: date, user=None) -> int:
    qs = ParkedReview.objects.filter(decision='pending', day__lt=before)
    return (qs.filter(user=user) if user else qs).update(decision='expired')


def _parked(user):
    return Lead.objects.filter(owner=user, work_pool='legacy', stage__in=OPEN_STAGES, archived_at__isnull=True)


def _last_decision_before(day: date, lead_ref: str = 'pk'):
    return (ParkedReview.objects.filter(lead=OuterRef(lead_ref), day__lt=day).order_by('-day', '-pk').values('decision')[:1])


def _unreviewed(user, day: date):
    """Parked leads offered on an earlier day and never decided: they come back with the next batch, oldest offer first."""
    return (_parked(user).annotate(last_decision=Subquery(_last_decision_before(day)), first_offer=Min('parked_reviews__day'))
            .filter(last_decision__in=['pending', 'expired']).order_by('first_offer', 'pk'))


def _candidates(user, day: date):
    wait = CompanySettings.get().parked_review_wait_days
    recently_put_back = ParkedReview.objects.filter(decision='put_back', day__gt=day - timedelta(days=wait)).values('lead_id')
    robotic = Lead.tags.through.objects.filter(lead_id=OuterRef('pk'), leadtag__name=ROBOTIC_TAG)
    return (_parked(user)
            .exclude(pk__in=recently_put_back)
            .annotate(robotic=Exists(robotic), last_review=Max('parked_reviews__day'),
                      reached=Case(When(first_contacted_at__isnull=False, then=1), default=0, output_field=IntegerField()))
            .order_by('-robotic', F('last_review').asc(nulls_first=True), '-reached', '-value', 'pk'))


def review_queue(user, day: date | None = None):
    """Today's offers for this person, made on first use: everything left undecided on earlier days, then a fresh batch of
    the daily size. Empty on non-working days or when the review is off."""
    day = day or india.today()
    _expire(day, user)
    rows = ParkedReview.objects.filter(user=user, day=day)
    if not rows.exists():
        size = CompanySettings.get().legacy_daily_quota
        if size <= 0 or not india.is_working_day(day):
            return rows.none()
        carried = list(_unreviewed(user, day).values_list('pk', flat=True))
        pick = carried + list(_candidates(user, day).exclude(pk__in=carried).values_list('pk', flat=True)[:size])
        ParkedReview.objects.bulk_create([ParkedReview(lead_id=pk, user=user, day=day) for pk in pick], ignore_conflicts=True)
    last_note = (LeadActivity.objects.filter(lead=OuterRef('lead_id'))
                 .exclude(kind__in=['system', 'assignment', 'stage']).order_by('-occurred_at').values('summary')[:1])
    return (ParkedReview.objects.filter(user=user, day=day).select_related('lead', 'lead__source')
            .prefetch_related('lead__tags')
            .annotate(last_note=Subquery(last_note), previous=Subquery(_last_decision_before(day, 'lead_id'))))


def build_all_queues(day: date | None = None) -> dict:
    """The daily job: make today's offers for every owner of parked leads who is working, and tell them once."""
    from django.contrib.auth import get_user_model
    day = day or india.today()
    _expire(day)
    out = {}
    if not india.is_working_day(day):
        return out
    owners = get_user_model().objects.filter(
        is_active=True, id__in=Lead.objects.filter(work_pool='legacy', archived_at__isnull=True, stage__in=OPEN_STAGES).values('owner_id'))
    for user in owners:
        profile = getattr(user, 'crm_profile', None)
        if profile and (not profile.is_available or (profile.unavailable_until and profile.unavailable_until >= day)):
            continue
        n = review_queue(user, day).filter(decision='pending').count()
        if n:
            out[user.pk] = n
            notify.notify([user], f'{n} parked leads to review today', body='Work it, put it back or close it: one tap each.',
                          url=reverse('crm:my_day') + '?tab=review', event_type='parked_review',
                          dedupe_key=f'parked-review:{user.pk}:{day.isoformat()}')
    return out


def _open_review(review: ParkedReview, actor) -> ParkedReview:
    review = ParkedReview.objects.select_for_update().select_related('lead').get(pk=review.pk)
    if review.user_id != actor.pk and not permissions.has_perm(actor, 'leads', 'assign'):
        raise svc.LeadError('This review belongs to someone else.')
    if review.decision != 'pending':
        raise svc.LeadError(f'Already decided: {review.get_decision_display()}.')
    if review.day != india.today():
        raise svc.LeadError('This offer was for another day.')
    lead = review.lead
    if lead.archived_at or not lead.is_open or lead.work_pool != 'legacy':
        raise svc.LeadError(f'{lead.code} is no longer parked.')
    return review


def _decided(review, decision, actor, reason='', note=''):
    review.decision, review.reason, review.note, review.decided_at = decision, reason, note[:200], timezone.now()
    review.save(update_fields=['decision', 'reason', 'note', 'decided_at'])
    audit.log(f'lead.parked_review.{decision}', review.lead, actor=actor, changes={'reason': reason} if reason else None)


def work(review: ParkedReview, actor, *, kind: str, due_at: datetime, purpose: str = '') -> Lead:
    """Bring the lead back to the daily list with the next step the owner chose."""
    with transaction.atomic():
        review = _open_review(review, actor)
        lead = svc._lock(review.lead)
        now = timezone.now()
        lead.follow_ups.filter(status='pending').update(status='cancelled', completed_at=now,
                                                         outcome='Replaced by the next step chosen in the parked review')
        svc.unpark(lead, actor, 'Back on the daily list from the parked review')
        svc.schedule_follow_up(lead, kind=kind, due_at=due_at, assignee=lead.owner or actor,
                               purpose=purpose or 'Picked from the parked review', actor=actor)
        _decided(review, 'worked', actor, kind)
    return lead


def put_back(review: ParkedReview, actor, *, reason: str, note: str = '') -> ParkedReview:
    """Keep it parked; it is not offered again for the waiting period. The third put-back in a row makes it Inactive."""
    if reason not in dict(ParkedReview.PUT_BACK_REASONS):
        raise svc.LeadError('Choose why it goes back.')
    with transaction.atomic():
        review = _open_review(review, actor)
        lead = review.lead
        _decided(review, 'put_back', actor, reason, note)
        label = dict(ParkedReview.PUT_BACK_REASONS)[reason]
        LeadActivity.objects.create(lead=lead, kind='system', actor=actor, source_label='parked_review',
                                    summary=f'Kept parked after review: {label}' + (f'. {note}' if note else ''))
        last_worked = (lead.parked_reviews.filter(decision='worked').aggregate(d=Max('day'))['d']) or date.min
        streak = lead.parked_reviews.filter(decision='put_back', day__gt=last_worked).count()
        if streak >= PUT_BACKS_BEFORE_INACTIVE and lead.tags.filter(name=ROBOTIC_TAG).exists():
            lead.tags.remove(_tag(ROBOTIC_TAG))
            lead.tags.add(_tag(INACTIVE_TAG))
            LeadActivity.objects.create(lead=lead, kind='system', source_label='parked_review',
                                        summary=f'Moved to Inactive: put back {streak} times with no result')
    return review


def close(review: ParkedReview, actor, *, reason: str, notes: str = ''):
    """Mark the lead lost. Returns the approval request when the deal is big enough to need one."""
    if reason not in dict(CLOSE_REASONS):
        raise svc.LeadError('Choose why it is closed.')
    with transaction.atomic():
        review = _open_review(review, actor)
        _, req = svc.mark_lost(review.lead, actor, reason=reason, notes=notes)
        _decided(review, 'closed', actor, reason, 'Waiting for approval' if req else notes)
    return req


def day_summary(user, day: date) -> dict:
    counts = dict(ParkedReview.objects.filter(user=user, day=day).values_list('decision').annotate(n=Count('id')))
    return {'offered': sum(counts.values()), 'worked': counts.get('worked', 0), 'put_back': counts.get('put_back', 0),
            'closed': counts.get('closed', 0), 'left': counts.get('pending', 0) + counts.get('expired', 0)}


def month_results(user, day: date) -> dict:
    worked = ParkedReview.objects.filter(user=user, decision='worked', day__gte=day.replace(day=1), day__lte=day).values('lead_id')
    return {'worked': worked.count(), 'won': Lead.objects.filter(pk__in=worked, stage='won').count()}
