"""End-of-day sign-off.

Rules, in the order they apply:

* Everyone whose time is tracked (all staff except administrators) asks for a sign-off before they sign out, once the company
  setting is on. Someone on approved leave, or who has not started their day, has nothing to sign off.
* The request goes to the person's manager (when that manager is on approved leave or marked unavailable, to the manager above them,
  and so on up) and, always, to every administrator. Any of them can decide; the others are told who did.
* The reviewer approves or returns it. A return needs a reason; the person fixes what was asked and asks again, as many times as it
  takes. Every round is kept.
* Approval ends the working day at the time of the request (not the time of the approval) and signs the person out everywhere. Each
  device lands on the sign-in page at its next page load with the day's report open to copy (see `report_to_show`).
* A request left waiting longer than the company's limit is also sent to the reviewer's own manager. A day that was worked but never
  signed off is recorded as missed after midnight; a request still waiting stays in the queue for the morning."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from crm.core import audit, crypto, notify, permissions
from crm.core.forms import validate_upload
from crm.models import CompanySettings, DailyReport, DaySignoff, SignoffFile, SignoffRound, UserSession, WorkPeriod

from . import review

logger = logging.getLogger('crm.signoff')

FILE_TYPES = ('.png', '.jpg', '.jpeg', '.webp', '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.csv', '.txt', '.zip')
MAX_FILES = 10
MIN_NOTE = 10


class SignoffError(Exception):
    pass


def _name(user) -> str:
    return user.get_full_name() or user.get_username()


# ---------------------------------------------------------------- who

def required() -> bool:
    return CompanySettings.get().signoff_required


def _on_leave(user, day: date) -> bool:
    from crm.modules.hr.rules import on_leave_ids
    return user.pk in on_leave_ids([user.pk], day)


def applies_to(user, day: date | None = None) -> bool:
    """Tracked staff who are not on approved leave that day."""
    from crm.modules.worktime import services as wt
    if not wt.tracked(user):
        return False
    return not _on_leave(user, day or wt.local_day())


def _away(user, day: date) -> bool:
    profile = getattr(user, 'crm_profile', None)
    return not user.is_active or (profile is not None and not profile.is_available) or _on_leave(user, day)


def _chain(user):
    """The people above someone, nearest first. Stops at a loop."""
    seen, m = {user.pk}, notify.manager_of(user)
    while m is not None and m.pk not in seen:
        yield m
        seen.add(m.pk)
        m = notify.manager_of(m)


def reviewer_for(user, day: date):
    """Their manager, or the first one above who is at work; the owners' first account when the chain runs out."""
    for m in _chain(user):
        if not _away(m, day):
            return m
    return next((o for o in notify.owners() if o.pk != user.pk), None)


def deciders(user, day: date, reviewer=None) -> list:
    """Everyone a request goes to: the person's reviewer first, then every administrator. Any of them may approve or return it."""
    reviewer = reviewer or reviewer_for(user, day)
    out = [reviewer] if reviewer else []
    seen = {u.pk for u in out} | {user.pk}
    return out + [o for o in notify.owners() if o.pk not in seen]


def names(users) -> str:
    """Veena or Achu; Veena, Divya or Achu."""
    names_ = [_name(u) for u in users]
    return ' or '.join(names_) if len(names_) < 3 else ', '.join(names_[:-1]) + ' or ' + names_[-1]


def can_review(actor, s: DaySignoff) -> bool:
    if actor is None or actor.pk == s.user_id:
        return False
    if actor.pk == s.reviewer_id or permissions.is_super_admin(actor):
        return True
    return any(m.pk == actor.pk for m in _chain(s.user))


def can_view(actor, s: DaySignoff) -> bool:
    return actor.pk == s.user_id or can_review(actor, s)


def today_for(user) -> DaySignoff | None:
    from crm.modules.worktime import services as wt
    return DaySignoff.objects.filter(user=user, day=wt.local_day()).first()


def waiting_for(actor):
    """Requests this person can decide now, oldest first."""
    rows = DaySignoff.objects.filter(status='requested').select_related('user', 'reviewer').order_by('requested_at')
    return [s for s in rows if can_review(actor, s)]


# ---------------------------------------------------------------- asking

def _save_files(rnd: SignoffRound, uploads) -> None:
    if len(uploads) > MAX_FILES:
        raise SignoffError(f'Attach at most {MAX_FILES} files.')
    for f in uploads:
        try:
            validate_upload(f, FILE_TYPES)
        except ValidationError as exc:
            raise SignoffError(f'{f.name}: ' + ' '.join(exc.messages)) from exc
        SignoffFile.objects.create(round=rnd, file=f, original_name=f.name[:255], size=f.size, sha256=crypto.sha256_file(f))


def request(user, *, note: str, files=(), now: datetime | None = None) -> DaySignoff:
    from crm.modules.worktime import services as wt
    now = now or timezone.now()
    day = wt.local_day(now)
    note = (note or '').strip()
    if not applies_to(user, day):
        raise SignoffError('Your day does not need a sign-off.')
    if not WorkPeriod.objects.filter(user=user, day=day).exists():
        raise SignoffError('Your day has not started, so there is nothing to sign off.')
    if len(note) < MIN_NOTE:
        raise SignoffError('Write what you did today, what is pending and anything blocking you.')
    reviewer = reviewer_for(user, day)
    to = deciders(user, day, reviewer)
    if not to:
        raise SignoffError('Nobody can review your day. Ask an administrator to set your manager.')
    with transaction.atomic():
        s, _ = DaySignoff.objects.select_for_update().get_or_create(user=user, day=day)
        if s.status == 'requested' and s.rounds.exists():
            raise SignoffError('Your request is already waiting for review.')
        if s.status == 'approved':
            raise SignoffError('Your day is already signed off.')
        seq = s.rounds.count() + 1
        rnd = SignoffRound.objects.create(signoff=s, seq=seq, requested_at=now, note=note[:4000], review=review.build(user, day, now))
        _save_files(rnd, list(files))
        s.status, s.reviewer, s.requested_at = 'requested', reviewer, now
        s.escalated_at = s.decided_by = s.decided_at = None
        s.save()
        audit.log('signoff.requested', s, actor=user, changes={'day': day.isoformat(), 'round': seq, 'sent_to': [_name(u) for u in to]})
    again = ' again' if seq > 1 else ''
    notify.notify(to, f'{_name(user)} asks to sign off{again}', body=note[:200], url=reverse('crm:signoff_detail', args=[s.pk]),
                  event_type='signoff_requested', level='info', dedupe_key=f'signoff:{s.pk}:{seq}')
    return s


# ---------------------------------------------------------------- deciding

def decide(s: DaySignoff, actor, *, approve: bool, reason: str = '', now: datetime | None = None) -> DaySignoff:
    from crm.modules.worktime import services as wt
    now = now or timezone.now()
    reason = (reason or '').strip()
    if not can_review(actor, s):
        raise PermissionDenied('You cannot review this day.')
    if not approve and len(reason) < 5:
        raise SignoffError('Write what needs fixing, so they know what to do before asking again.')
    with transaction.atomic():
        s = DaySignoff.objects.select_for_update().get(pk=s.pk)
        if s.status != 'requested':
            raise SignoffError('This request was already decided.')
        rnd = s.latest_round()
        rnd.decision, rnd.decided_by, rnd.decided_at, rnd.reason = ('approved' if approve else 'returned'), actor, now, reason[:4000]
        rnd.save(update_fields=['decision', 'decided_by', 'decided_at', 'reason'])
        s.status, s.decided_by, s.decided_at = ('approved' if approve else 'returned'), actor, now
        s.save(update_fields=['status', 'decided_by', 'decided_at'])
        audit.log('signoff.approved' if approve else 'signoff.returned', s, actor=actor,
                  changes={'day': s.day.isoformat(), 'round': rnd.seq}, reason=reason)
    others = [u for u in deciders(s.user, s.day, s.reviewer) if u.pk != actor.pk]
    if others:                                 # so nobody else opens a request that is already decided
        notify.notify(others, f"{_name(actor)} {'approved' if approve else 'returned'} {_name(s.user)}'s sign-off",
                      body=reason[:200], url=reverse('crm:signoff_detail', args=[s.pk]), event_type='signoff_decided', level='info',
                      dedupe_key=f'signoff-done:{s.pk}:{rnd.seq}')
    if approve:
        wt.end_day_at(s.user, s.day, s.requested_at)
        if s.day == wt.local_day(now):
            # Ended, not deleted: the middleware signs each device out at its next page load and shows the report there.
            UserSession.objects.filter(user=s.user, ended_at__isnull=True).update(ended_at=now)
        notify.notify([s.user], 'Your day is signed off', body=reason or f'{_name(actor)} signed off your day. You are signed out.',
                      url=reverse('crm:my_signoff'), event_type='signoff_approved', level='success', dedupe_key=f'signoff-ok:{s.pk}')
    else:
        notify.notify([s.user], 'Your sign-off was returned', body=reason[:300], url=reverse('crm:my_signoff'),
                      event_type='signoff_returned', level='warning', dedupe_key=f'signoff-back:{s.pk}:{rnd.seq}')
    return s


# ---------------------------------------------------------------- signing out

def logout_allowed(user) -> tuple[bool, str]:
    """Signing out needs today's sign-off while the setting is on. Someone who never started their day can always leave."""
    from crm.modules.worktime import services as wt
    if not required() or not applies_to(user):
        return True, ''
    day = wt.local_day()
    if not WorkPeriod.objects.filter(user=user, day=day).exists():
        return True, ''
    s = DaySignoff.objects.filter(user=user, day=day).first()
    if s and s.status == 'approved':
        return True, ''
    if s and s.status == 'requested':
        return False, f'Your sign-off is waiting for {names(deciders(user, day, s.reviewer))}. You are signed out when it is approved.'
    if s and s.status == 'returned':
        return False, 'Your sign-off was returned. Fix what was asked and request it again.'
    return False, 'Ask your manager to sign off your day before you sign out.'


def report_to_show(user, now: datetime | None = None) -> DailyReport | None:
    """The report of the person's most recent signed-off day, for the sign-in page they land on when the approval signs them out.
    Only within a day of the approval, so an old report never pops up."""
    now = now or timezone.now()
    s = (DaySignoff.objects.filter(user=user, status='approved', decided_at__gte=now - timedelta(days=1))
         .order_by('-decided_at').first())
    if s is None:
        return None
    return DailyReport.objects.filter(user=user, day=s.day).order_by('-seq').first()


def needs_request(user) -> bool:
    """Show "Request sign-off" in place of "Sign out"."""
    allowed, _ = logout_allowed(user)
    return not allowed


# ---------------------------------------------------------------- jobs

def escalate(now: datetime | None = None) -> int:
    """Requests waiting longer than the limit: a reminder, once, to everyone who can decide and to the reviewer's own manager."""
    now = now or timezone.now()
    limit = timedelta(minutes=CompanySettings.get().signoff_escalate_minutes)
    n = 0
    for s in DaySignoff.objects.filter(status='requested', escalated_at__isnull=True, requested_at__lte=now - limit).select_related('user', 'reviewer'):
        above = next((m for m in _chain(s.reviewer) if m.pk != s.user_id), None) if s.reviewer else None
        to = deciders(s.user, s.day, s.reviewer)
        if above and above.pk not in {u.pk for u in to}:
            to.append(above)
        if not to:
            continue
        DaySignoff.objects.filter(pk=s.pk).update(escalated_at=now)
        waited = int((now - s.requested_at).total_seconds() // 60)
        notify.notify(to, f"{_name(s.user)}'s sign-off is waiting", body=f'Asked {waited} minutes ago. Waiting for {names(deciders(s.user, s.day, s.reviewer))}.',
                      url=reverse('crm:signoff_detail', args=[s.pk]), event_type='signoff_escalated', level='warning',
                      dedupe_key=f'signoff-up:{s.pk}:{s.rounds.count()}')
        audit.log('signoff.escalated', s, actor=None, changes={'to': [_name(u) for u in to], 'waited_minutes': waited})
        n += 1
    return n


def record_missed(day: date) -> int:
    """After the day: everyone who worked but was never signed off, or was returned and did not ask again, is recorded as missed.
    Everyone who reviews them gets one list."""
    from crm.modules.worktime import services as wt
    if not required():
        return 0
    worked = set(WorkPeriod.objects.filter(day=day).values_list('user_id', flat=True))
    missed = []
    for user in wt.tracked_users():
        if user.pk not in worked or not applies_to(user, day):
            continue
        s, made = DaySignoff.objects.get_or_create(user=user, day=day, defaults={'status': 'missed', 'reviewer': reviewer_for(user, day)})
        if not made and s.status != 'returned':
            continue
        if not made:
            DaySignoff.objects.filter(pk=s.pk).update(status='missed')
        audit.log('signoff.missed', s, actor=None, changes={'day': day.isoformat()})
        missed.append(s)
    by_person: dict = {}
    for s in missed:
        for u in deciders(s.user, day, s.reviewer):
            by_person.setdefault(u, []).append(_name(s.user))
    for person, people in by_person.items():
        notify.notify([person], f'Not signed off on {day:%d %b}: {len(people)}', body=', '.join(people), url=reverse('crm:signoff_queue'),
                      event_type='signoff_missed', level='warning', dedupe_key=f'signoff-missed:{person.pk}:{day}')
    return len(missed)
