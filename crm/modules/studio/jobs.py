"""Scheduled work for client requirements and tasks. Both jobs are safe to run twice: submitting a batch is guarded by its own state, and every
reminder carries a dedupe key for the day it is about."""
from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

from crm.core import india, notify
from crm.models import WorkTask, Requirement
from crm.models.work import ACTIVE, WORKING

from . import services

logger = logging.getLogger('crm.work')

DRAFT_GRACE_MINUTES = 30
UNASSIGNED_HOURS = 4
CLIENT_WAIT_DAYS = 3
QUESTION_HOURS = 24
FINISH_HOURS = 24


def stale_drafts() -> int:
    """A client who uploaded photos and then lost signal or closed the app never pressed Send. After half an hour the photos are
    sent for them, so nothing they uploaded is ever lost. Empty drafts older than two days are cleared."""
    cutoff = timezone.now() - timedelta(minutes=DRAFT_GRACE_MINUTES)
    sent = 0
    for requirement in Requirement.objects.filter(submitted_at__isnull=True, updated_at__lt=cutoff, tasks__isnull=False).distinct():
        try:
            services.submit(requirement, requirement.submitted_by, '', auto=True)
            sent += 1
        except Exception:
            logger.exception('Could not send draft %s', requirement.pk)
    Requirement.objects.filter(submitted_at__isnull=True, tasks__isnull=True, created_at__lt=timezone.now() - timedelta(days=2)).delete()
    return sent


def reminders() -> int:
    """Deadlines, late work, photos nobody has picked up, and photos waiting too long for the client."""
    today = india.today()
    now = timezone.now()
    made = 0
    qs = WorkTask.objects.filter(archived_at__isnull=True, requirement__submitted_at__isnull=False).select_related('client', 'client__owner', 'assignee', 'coordinator')

    for a in qs.filter(status__in=WORKING + ['internal_review'], deadline__isnull=False, deadline__lte=today + timedelta(days=1), deadline__gte=today):
        when = 'today' if a.deadline == today else 'tomorrow'
        people = [a.assignee] if a.assignee_id else []
        made += notify.notify(people, f'{a.number} is due {when}', body=f'{a.client_name}. Due {a.deadline:%d %b}.', url=services.url_for(a),
                              event_type='work_deadline_soon', dedupe_key=f'imgdue:{a.pk}:{a.deadline:%Y%m%d}:{when}')

    late = list(qs.filter(status__in=ACTIVE, deadline__lt=today))
    for a in late:
        people = ([a.assignee] if a.assignee_id and a.status in WORKING + ['internal_review'] else []) + services.coordinators_for(a)
        made += notify.notify(people, f'{a.number} is late', body=f'{a.client_name}. Was due {a.deadline:%d %b}.', url=services.url_for(a),
                              event_type='work_overdue', level='warning', dedupe_key=f'imglate:{a.pk}:{today:%Y%m%d}')
    if late:
        made += notify.notify(list(services.users_with_role(services.HR_ROLE)) + list(notify.owners()), f'{len(late)} task{"s" if len(late) != 1 else ""} {"are" if len(late) != 1 else "is"} late',
                              body='Open the work list to see who holds them.', url='/crm/studio/list/?quick=overdue', event_type='work_overdue_digest',
                              dedupe_key=f'imglatedigest:{today:%Y%m%d}')

    cutoff = now - timedelta(hours=UNASSIGNED_HOURS)
    for a in qs.filter(status='new', assignee__isnull=True, created_at__lt=cutoff):
        made += notify.notify(services.coordinators_for(a), f'{a.number} has no {services.assignee_label(a.category).lower()} yet', body=f'{a.client.display_name} sent it more than {UNASSIGNED_HOURS} hours ago.' if a.has_client_step else f'{a.title}. Created more than {UNASSIGNED_HOURS} hours ago.',
                              url=services.url_for(a), event_type='work_unassigned', level='warning', dedupe_key=f'imgunassigned:{a.pk}:{today:%Y%m%d}')

    for a in qs.filter(status='client_review', client_wait_since__lt=now - timedelta(days=CLIENT_WAIT_DAYS)):
        days = (now - a.client_wait_since).days
        made += notify.notify(services.coordinators_for(a), f'{a.client.display_name} has not answered on {a.number}',
                              body=f'Waiting {days} days. A quick call may help.', url=services.url_for(a), event_type='work_client_wait',
                              dedupe_key=f'imgwait:{a.pk}:{today.isocalendar()[1]}')
        made += notify.notify(list(services.client_users(a.client)), f'Your {a.noun} {a.number} is waiting for you',
                              body='Please approve it or ask for a change.', url=services.url_for(a), event_type='work_client_nudge',
                              dedupe_key=f'imgnudge:{a.pk}:{today.isocalendar()[1]}')
    # questions nobody has answered for a day: the people asked are reminded once a day
    from crm.models import WorkQuestion
    for q in (WorkQuestion.objects.filter(answered_at__isnull=True, created_at__lt=now - timedelta(hours=QUESTION_HOURS), task__archived_at__isnull=True)
              .exclude(task__status__in=('delivered', 'cancelled')).select_related('task', 'task__client', 'task__assignee', 'task__coordinator')):
        a = q.task
        if q.audience == 'client' and a.client_id:
            people, body = list(services.client_users(a.client)), 'We are waiting for your answer. Work goes faster once you reply.'
        else:
            people = [u for u in ([a.assignee] if a.assignee_id else []) + services.coordinators_for(a) if u.pk != q.asked_by_id]
            body = f'Asked by {services.name_of(q.asked_by)}: {q.body[:150]}'
        made += notify.notify(people, f'A question on {a.number} is waiting for an answer', body=body, url=services.url_for(a),
                              event_type='work_question_wait', level='warning', dedupe_key=f'qwait:{q.pk}:{today:%Y%m%d}')
    # approved but no production files yet: the person doing the work is reminded
    for a in qs.filter(services.needs_production_q(), status_changed_at__lt=now - timedelta(hours=FINISH_HOURS)):
        made += notify.notify([a.assignee] if a.assignee_id else services.coordinators_for(a), f'{a.number} is approved: upload the production files',
                              body=f'{a.client.display_name} approved it. Upload the clean files so it can be delivered.', url=services.url_for(a),
                              event_type='work_production_wait', level='warning', dedupe_key=f'prodwait:{a.pk}:{today:%Y%m%d}')
    # everything is in but nobody delivered it: the coordinator is reminded
    for a in qs.filter(services.ready_to_deliver_q(), status_changed_at__lt=now - timedelta(hours=FINISH_HOURS)):
        made += notify.notify(services.coordinators_for(a), f'{a.number} is ready to deliver', body=f'{a.client.display_name}. Deliver it to the client.',
                              url=services.url_for(a), event_type='work_deliver_wait', level='warning', dedupe_key=f'delwait:{a.pk}:{today:%Y%m%d}')
    services.close_forgotten_timers()
    from . import ads
    made += ads.remind()
    return made
