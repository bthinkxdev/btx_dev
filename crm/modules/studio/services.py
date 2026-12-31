"""The rules for client work: who may do what, every status move, and the timeline row each action leaves behind.

Views call these functions and nothing else changes a task. Each one checks permission, runs in a transaction, writes the
timeline event (who, what, before, after, why) and tells the right people, so no path can skip the history."""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import timedelta
from typing import Iterable

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import OperationalError, transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.urls import reverse
from django.utils import timezone

from crm.core import audit, india, notify, numbering, permissions
from crm.models import ClientAccess, WorkNote, WorkNoteAck, WorkPin, WorkQuestion, WorkTime, WorkSeen, WorkTask, WorkEvent, Requirement, WorkVersion, WorkVoice
from crm.models.work import ACTIVE, CATEGORIES, DONE, NOTE_LABELS, NOUNS, PRIORITIES, SOURCE_LABELS, STATUS_LABELS, WORKING

from . import briefs, storage

logger = logging.getLogger('crm.work')

MODULE = 'studio'
MAX_FILES_PER_REQUIREMENT = 40
EDITOR_ROLE = 'image_editor'

# A requirement is SUB-0001. Every task, whatever kind of work, has one short id from a single counter: #111, #112 (numbering.allocate_task_id).
REQUIREMENT_SERIES = 'SUB'
HR_ROLE = 'hr_manager'


class WorkError(Exception):
    """A rule was not met. The message is written for the person to read."""


# ---- who can move a photo from one status to the next.
#   C = coordinator (a person with the Approve permission for this photo's client)
#   E = the editor the photo is assigned to (a coordinator may also act for them)
#   K = the client's own login (a coordinator may act for them, with a reason)
FLOW = {
    # One waiting room: a new task waits in "New request" until someone takes it. Assigning moves it on.
    'new': {'clarification': 'C', 'on_hold': 'C', 'cancelled': 'C'},
    'clarification': {'new': 'C', 'on_hold': 'C', 'cancelled': 'C'},
    'assigned': {'editing': 'EC', 'clarification': 'EC', 'new': 'C', 'on_hold': 'C', 'cancelled': 'C'},
    'editing': {'internal_review': 'EC', 'clarification': 'EC', 'on_hold': 'C', 'cancelled': 'C'},
    'internal_review': {'client_review': 'C', 'changes_internal': 'C', 'on_hold': 'C', 'cancelled': 'C'},
    'changes_internal': {'editing': 'EC', 'internal_review': 'EC', 'clarification': 'EC', 'on_hold': 'C', 'cancelled': 'C'},
    'supervisor_review': {'client_review': 'S', 'changes_internal': 'S', 'on_hold': 'C', 'cancelled': 'C'},          # S = supervisor or administrator
    'client_review': {'approved': 'KC', 'revision_requested': 'KC', 'on_hold': 'C', 'cancelled': 'C'},
    'revision_requested': {'revision_in_progress': 'EC', 'new': 'C', 'on_hold': 'C', 'cancelled': 'C'},
    'revision_in_progress': {'internal_review': 'EC', 'clarification': 'EC', 'on_hold': 'C', 'cancelled': 'C'},
    # Approved means approved: the client cannot ask for more rounds afterwards. Only a coordinator can reopen it, with a reason, for a
    # genuine mistake; that reopening counts as a revision and is raised as an extra when past the included rounds.
    'approved': {'scheduled': 'C', 'delivered': 'C', 'revision_requested': 'C'},
    'scheduled': {'delivered': 'C', 'revision_requested': 'C', 'on_hold': 'C', 'cancelled': 'C'},
    'delivered': {'revision_requested': 'C'},
    'on_hold': {},                                    # resume() sends it back to where it was
    'cancelled': {'new': 'C'},
}
REASON_NEEDED = {'clarification', 'on_hold', 'cancelled', 'changes_internal', 'revision_requested'}
# Kept only so old history still reads right. No task moves into them any more: they were folded into "New request".
RETIRED_STATUSES = ('coordinator_review', 'ready')


def moves_from(task) -> dict:
    """The moves open to this task from where it is now, each with who may make it. Two things change the standard journey: a task
    that needs a supervisor's approval passes through them, and a task with no client step ends as Completed instead of going out."""
    frm = task.status
    moves = dict(FLOW.get(frm, {}))
    if frm == 'internal_review' and task.needs_approval:
        moves['client_review'] = 'S'
        moves['supervisor_review'] = 'C'
    if task.has_client_step:
        return moves
    moves.pop('clarification', None)                    # there is no client to ask
    if frm == 'assigned':
        moves['internal_review'] = 'EC'                 # the team's own work can be finished in one tap, with or without pressing Start
    if frm in ('internal_review', 'supervisor_review'):
        moves.pop('client_review', None)
        moves['approved'] = 'S' if frm == 'supervisor_review' or task.needs_approval else 'C'
    elif frm == 'approved':
        moves = {'changes_internal': 'C'}               # completed, but it can be sent back
    return moves


# Moves that mean work is being done or signed off. None of them happens before a supervisor has approved the task itself.
NEEDS_OK_FIRST = {'editing', 'revision_in_progress', 'internal_review', 'supervisor_review', 'client_review', 'approved', 'scheduled', 'delivered'}
# The client sees these moves in their own timeline. The others are internal steps.
CLIENT_SEES = {'clarification': 'We have a question about your photo.', 'editing': 'Editing has started.',
               'client_review': 'Your edited photo is ready for you to review.',
               'revision_requested': 'A revision was requested.', 'revision_in_progress': 'We started the changes you asked for.',
               'approved': 'The work was approved.', 'scheduled': 'It is scheduled to go out.', 'delivered': 'The final photo was delivered.',
               'on_hold': 'The photo is on hold.', 'cancelled': 'The photo was cancelled.', 'new': 'We received your reply.'}


# ---------------------------------------------------------------- people

def name_of(user) -> str:
    return (user.get_full_name() or user.get_username()) if user else 'The system'


def role_of(user) -> str:
    if user is None:
        return 'System'
    if permissions.is_client(user):
        return 'Client'
    if permissions.is_super_admin(user):
        return 'Owner'
    profile = getattr(user, 'crm_profile', None)
    role = profile.roles.order_by('name').first() if profile else None
    return role.name if role else 'Staff'


def client_user_ids(client) -> list[int]:
    return list(ClientAccess.objects.filter(client=client, user__is_active=True).values_list('user_id', flat=True))


def client_users(client):
    return get_user_model().objects.filter(pk__in=client_user_ids(client))


def clients_of(task) -> list:
    """The client logins to keep informed about this task. Nobody, for an internal task or a meeting."""
    return list(client_users(task.client)) if task.has_client_step else []


def users_with_role(code: str):
    return get_user_model().objects.filter(is_active=True, crm_profile__roles__code=code).distinct()


def roles_granting(action: str) -> list[str]:
    from crm.models import Role
    return [r.code for r in Role.objects.all() if isinstance(r.grants, dict) and (r.grants.get(MODULE) or {}).get(action)]


def supervisors_for(task) -> list:
    """Who can approve work waiting for a supervisor: the people with that permission, and the owners."""
    people = list(get_user_model().objects.filter(is_active=True, crm_profile__roles__code__in=roles_granting('override'))
                  .exclude(portal_access__isnull=False).distinct())
    known = {u.pk for u in people}
    return people + [u for u in notify.owners() if u.pk not in known]


# Who does which kind of work. The administrators can do any of it themselves, so they are always on the list, and so are the
# company's own developers and designers (the Team Member role).
STAFF_ROLE = 'team_member'
SPECIALIST_ROLES = {
    'photo_edit': (EDITOR_ROLE, 'creative_specialist', STAFF_ROLE),
    'creative': ('creative_specialist', STAFF_ROLE),
    'video': ('creative_specialist', STAFF_ROLE),
    'advertisement': ('ads_expert', STAFF_ROLE),
    'campaign': ('ads_expert', STAFF_ROLE),
    'website': ('creative_specialist', 'ads_expert', STAFF_ROLE),
    'development': (STAFF_ROLE,), 'bug': (STAFF_ROLE,), 'qa': (STAFF_ROLE,),
    'other': ('creative_specialist', 'ads_expert', STAFF_ROLE),
}
ASSIGNEE_LABELS = {'photo_edit': 'Editor', 'creative': 'Designer', 'video': 'Designer', 'advertisement': 'Ads expert',
                   'campaign': 'Ads expert', 'website': 'Specialist', 'development': 'Developer', 'bug': 'Developer', 'qa': 'Tester',
                   'meeting': 'Person', 'other': 'Specialist'}
CATEGORY_LABELS = dict(CATEGORIES)


def assignees_for(category: str | None = None, *, internal: bool = False):
    """Who a task of this kind can be given to. An internal task or a meeting can go to anyone on the team who can work a task."""
    from django.db.models import Q
    if internal or category == 'meeting':
        roles = roles_granting('edit')
    elif category:
        roles = SPECIALIST_ROLES.get(category, ('creative_specialist', 'ads_expert', STAFF_ROLE))
    else:
        roles = sorted({r for rs in SPECIALIST_ROLES.values() for r in rs} | set(roles_granting('edit')))
    return (get_user_model().objects.filter(is_active=True)
            .filter(Q(crm_profile__roles__code__in=roles) | Q(is_superuser=True) | Q(crm_profile__roles__code='owner'))
            .exclude(portal_access__isnull=False).exclude(username__startswith='business_manager')
            .distinct().order_by('first_name', 'username'))


def editors():
    """The people who can edit photos. Kept for the older callers; new code asks for the category it needs."""
    return assignees_for('photo_edit')


def assignee_label(category: str, *, internal: bool = False) -> str:
    if internal:
        return 'Person'
    return ASSIGNEE_LABELS.get(category, 'Specialist')


def noun(task_or_category) -> str:
    """What to call one piece of work in a sentence: a photo, a design, a video, an ad... and just a task when it is internal."""
    if isinstance(task_or_category, str):
        return NOUNS.get(task_or_category, 'request')
    return task_or_category.noun


def client_line(task, to: str) -> str:
    """What the client reads in their timeline when a task moves."""
    if task.category == 'photo_edit' or to not in CLIENT_SEES:
        return CLIENT_SEES.get(to, '')
    n = noun(task)
    return {'clarification': f'We have a question about your {n}.', 'editing': 'Work has started.',
            'client_review': f'Your {n} is ready for you to review.', 'delivered': f'Your {n} was delivered.',
            'on_hold': f'The {n} is on hold.', 'cancelled': f'The {n} was cancelled.'}.get(to, CLIENT_SEES[to])


def coordinator_for(task):
    """The sales person looking after this client's photos: the one named on the photo, else the client's owner."""
    for u in (task.coordinator, task.client.owner if task.client_id else None):
        if u is not None and u.is_active and not permissions.is_client(u):
            return u
    return None


def coordinators_for(task) -> list:
    people = [coordinator_for(task)]
    return [p for p in people if p is not None] or list(notify.owners())


def is_coordinator(user, task) -> bool:
    if user is None or not user.is_authenticated or permissions.is_client(user):
        return False
    if permissions.is_super_admin(user):
        return True
    return permissions.has_perm(user, MODULE, 'approve') and permissions.in_scope(user, MODULE, 'approve', task)


def is_supervisor(user, task) -> bool:
    """May step in on this task: the supervisor role (the Override permission), or an administrator."""
    if user is None or not user.is_authenticated or permissions.is_client(user):
        return False
    if permissions.is_super_admin(user):
        return True
    return permissions.has_perm(user, MODULE, 'override') and permissions.in_scope(user, MODULE, 'override', task)


def is_editor_of(user, task) -> bool:
    return bool(user and user.is_authenticated and task.assignee_id == user.pk and permissions.has_perm(user, MODULE, 'edit'))


def is_client_of(user, task) -> bool:
    return bool(user and user.is_authenticated and permissions.is_client(user) and task.has_client_step
                and ClientAccess.objects.filter(user=user, client_id=task.client_id).exists())


def actor_kinds(user, task) -> set:
    kinds = set()
    if is_coordinator(user, task):
        kinds.add('C')
    if is_editor_of(user, task):
        kinds.add('E')
    if is_supervisor(user, task):
        kinds.add('S')
    if is_client_of(user, task):
        kinds.add('K')
    return kinds


def can_view(user, task) -> bool:
    return tasks_for(user).filter(pk=task.pk).exists()


def _need(user, task, letters: str, what: str):
    kinds = actor_kinds(user, task)
    if not (kinds & set(letters)):
        permissions.denied(user, MODULE, 'edit', detail=f'{what} on {task}')


# ---------------------------------------------------------------- what a person may see

def tasks_for(user):
    """Photos this person may open. Clients get only their own company's; staff get what their permission scope allows."""
    qs = WorkTask.objects.filter(requirement__submitted_at__isnull=False)
    qs = permissions.scoped(qs, user, MODULE, 'view')
    if permissions.is_client(user):
        qs = qs.filter(archived_at__isnull=True, client__isnull=False).exclude(category='meeting')
    return qs


# ---------------------------------------------------------------- my tasks: given to me, given out by me, waiting for my approval

NO_PRODUCTION = ('photo_edit', 'meeting', 'development', 'bug', 'qa')   # the approved work is the result; nothing else to hand over


def _has_production():
    return Exists(WorkVersion.objects.filter(task=OuterRef('pk'), kind='final'))


def needs_production_q() -> Q:
    """Approved client work still waiting for its production files: it stays on the designer's list until they are in."""
    return Q(status='approved', client__isnull=False) & ~Q(category__in=NO_PRODUCTION) & ~_has_production()


def ready_to_deliver_q() -> Q:
    """Approved client work with everything in place: the coordinator's next step is to deliver it."""
    return Q(status='approved', client__isnull=False) & ~Q(category='meeting') & (Q(category='photo_edit') | _has_production())


def open_q() -> Q:
    """Still needs someone: not finished, or approved but without its production files."""
    return ~Q(status__in=DONE) | needs_production_q()


def my_tasks(user, tab: str):
    """The open and finished tasks behind one tab of My tasks. Always inside what the person may see anyway."""
    from django.db.models import Q
    qs = tasks_for(user).filter(archived_at__isnull=True)
    if tab == 'to_me':
        return qs.filter(assignee=user)
    if tab == 'by_me':
        return qs.filter(Q(assigned_by=user) | Q(created_by=user))
    if tab == 'approve':
        return qs.exclude(status='cancelled').filter(Q(awaiting_ok=True) | Q(status='supervisor_review'))
    return qs


def mark_seen(user, task) -> None:
    """Looking at a task must never fail because the bookkeeping behind it could not be saved this second."""
    try:
        _mark_seen(user, task)
    except OperationalError:
        logger.warning('Could not record that %s opened task %s; the page still opens.', user, getattr(task, 'pk', task))


def _mark_seen(user, task) -> None:
    """Note that this person has looked at this task. The first time the person doing it opens it, that goes into the history."""
    if user is None or not user.is_authenticated or permissions.is_client(user):
        return
    now = timezone.now()
    with transaction.atomic():
        row, created = WorkSeen.objects.select_for_update().get_or_create(task_id=task.pk, user=user, defaults={'opened_at': now, 'seen_at': now})
        first = created
        if not created:
            first = task.assigned_at is not None and row.opened_at < task.assigned_at
            if first:
                row.opened_at = now
            row.seen_at = now
            row.save(update_fields=['opened_at', 'seen_at'])
        if first and task.assignee_id == user.pk and task.assigned_by_id not in (None, user.pk):
            # not an update to the task itself, so it must not light up as "Updated" for everyone else
            _event(task.requirement, 'opened', user, f'{name_of(user)} opened the {noun(task)}.', task=task, bump=False)


def annotate_seen(tasks, user) -> None:
    """Puts on each task what its row in My tasks needs: is it new to this person, has it changed since they looked, and has the
    person doing it opened it. Two queries, however many tasks."""
    ids = [t.pk for t in tasks]
    wanted = {user.pk} | {t.assignee_id for t in tasks if t.assignee_id}
    seen = {(s.task_id, s.user_id): s for s in WorkSeen.objects.filter(task_id__in=ids, user_id__in=wanted)}
    latest = {}
    for e in WorkEvent.objects.filter(task_id__in=ids).exclude(kind='opened').order_by('created_at', 'id'):
        latest[e.task_id] = e
    for t in tasks:
        mine = seen.get((t.pk, user.pk))
        t.is_new = t.assignee_id == user.pk and t.status not in DONE and (mine is None or (t.assigned_at is not None and mine.seen_at < t.assigned_at))
        t.is_updated = not t.is_new and mine is not None and t.last_activity_at > mine.seen_at
        theirs = seen.get((t.pk, t.assignee_id)) if t.assignee_id else None
        t.opened_at = theirs.opened_at if theirs is not None and (t.assigned_at is None or theirs.seen_at >= t.assigned_at) else None
        t.last_event = latest.get(t.pk)


def unseen_count(user) -> int:
    """How many open tasks given to this person they have not opened yet. The number beside My tasks in the menu."""
    from django.db.models import Exists, F, OuterRef, Q
    looked = WorkSeen.objects.filter(task=OuterRef('pk'), user=user).filter(Q(task__assigned_at__isnull=True) | Q(seen_at__gte=F('task__assigned_at')))
    return (WorkTask.objects.filter(assignee=user, archived_at__isnull=True, requirement__submitted_at__isnull=False, status__in=ACTIVE)
            .exclude(Exists(looked)).count())


def with_thumbs(qs, user):
    """Adds `thumb_id`: the picture to show for each photo. The newest edit when there is one (a client only counts edits that
    were sent to them), otherwise the original."""
    from django.db.models import OuterRef, Subquery
    from django.db.models.functions import Coalesce
    edits = WorkVersion.objects.filter(task=OuterRef('pk'), kind='edit', mime_type__startswith='image/')    # only a picture can be a thumbnail
    if permissions.is_client(user):
        edits = edits.filter(client_visible=True)
    orig = WorkVersion.objects.filter(task=OuterRef('pk'), kind='original', superseded_at__isnull=True)
    attached = WorkVersion.objects.filter(task=OuterRef('pk'), kind='reference', mime_type__startswith='image/')
    if permissions.is_client(user):
        attached = attached.filter(client_visible=True)
    return qs.annotate(thumb_id=Coalesce(Subquery(edits.order_by('-number').values('pk')[:1]),
                                         Subquery(orig.order_by('-number').values('pk')[:1]),
                                         Subquery(attached.order_by('number').values('pk')[:1])))


def requirements_for(user):
    qs = Requirement.objects.filter(submitted_at__isnull=False, pk__in=tasks_for(user).values('requirement_id'))
    return qs


def events_for(user, *, task=None, requirement=None):
    qs = WorkEvent.objects.select_related('actor', 'voice')
    if task is not None:
        qs = qs.filter(task=task)
    if requirement is not None:
        qs = qs.filter(requirement=requirement)
    if permissions.is_client(user):
        qs = qs.filter(visibility='client')
    return qs


def versions_for(user, task):
    qs = task.versions.all()
    if permissions.is_client(user):
        qs = qs.filter(client_visible=True)
    return qs


def version_visible_to(user, version) -> bool:
    if not can_view(user, version.task):
        return False
    if permissions.is_client(user):
        return version.client_visible
    return True


# ---------------------------------------------------------------- the timeline

def _event(requirement, kind, actor, summary, *, task=None, client_summary='', visibility='internal', field='', old='',
           new='', reason='', version=None, at=None, voice=None, bump: bool = True) -> WorkEvent:
    ev = WorkEvent.objects.create(
        requirement=requirement, task=task, version=version, voice=voice, kind=kind, actor=actor, actor_name=name_of(actor) if actor else 'The system',
        actor_role=role_of(actor), summary=summary, client_summary=client_summary, field=field, old_value=str(old)[:2000],
        new_value=str(new)[:2000], reason=reason[:2000], visibility=visibility, created_at=at or timezone.now())
    if task is not None and bump:
        WorkTask.objects.filter(pk=task.pk).update(last_activity_at=ev.created_at)
    return ev


def url_for(task) -> str:
    return reverse('crm:studio_detail', args=[task.pk])


def _tell(users: Iterable, actor, title: str, body: str, task, event, event_type: str, *, level='info', url=None):
    people = [u for u in users if u is not None and (actor is None or u.pk != actor.pk)]
    if people:
        notify.notify(people, title, body=body, url=url or url_for(task), event_type=event_type, level=level,
                      dedupe_key=f'img:{event.pk}:{event_type}')


def _lock(task) -> WorkTask:
    return WorkTask.objects.select_for_update(of=('self',)).select_related('client', 'client__owner', 'requirement', 'assignee', 'coordinator').get(pk=task.pk)


# ---------------------------------------------------------------- storing files

def _store(task, processed, *, kind, label, actor, client_visible, note='', draft=None, name='', post=None) -> WorkVersion:
    last = task.versions.order_by('-number').first()
    number = (last.number if last else 0) + 1
    folder = task.client_id or 'internal'
    key = storage.new_key(task.pk, folder, number, processed.ext)
    thumb_key = storage.new_key(task.pk, folder, number, 'jpg', thumb=True)
    store = storage.get_storage()
    store.put(key, processed.data, processed.mime)
    store.put(thumb_key, processed.thumb, 'image/jpeg')
    preview_key = ''
    if processed.preview:
        preview_key = storage.new_key(task.pk, folder, number, 'jpg', preview=True)
        store.put(preview_key, processed.preview, 'image/jpeg')
    return WorkVersion.objects.create(
        task=task, kind=kind, number=number, label=label, storage_key=key, thumb_key=thumb_key, preview_key=preview_key, original_name=(name or task_title(task))[:255],
        mime_type=processed.mime, size=len(processed.data), width=processed.width, height=processed.height,
        sha256=processed.sha256, note=note[:500], client_visible=client_visible, uploaded_by=actor, draft=draft, post=post,
        shared_at=timezone.now() if client_visible and kind == 'edit' else None)


def task_title(task) -> str:
    return task.title[:255]


# ---------------------------------------------------------------- uploading a batch (the client's flow)

def can_upload_for(user, client) -> bool:
    if user is None or not user.is_authenticated or not permissions.has_perm(user, MODULE, 'create'):
        return False
    if permissions.is_client(user):
        return ClientAccess.objects.filter(user=user, client=client).exists()
    from crm.models import Client
    return permissions.scoped(Client.objects.filter(pk=client.pk), user, 'clients', 'view').exists() or permissions.is_super_admin(user)


def add_draft_file(*, client, actor, batch: str, upload, category: str = 'photo_edit') -> WorkTask:
    """One file of a batch. Files are sent one by one so a bad signal loses one photo, not all of them."""
    if not batch or len(batch) > 40:
        raise WorkError('This upload is not valid. Reload the page and try again.')
    if not can_upload_for(actor, client):
        permissions.denied(actor, MODULE, 'create', detail=f'upload for client {client.pk}')
    processed = storage.process(upload)
    with transaction.atomic():
        requirement, _ = Requirement.objects.get_or_create(
            batch_token=batch, defaults={'client': client, 'submitted_by': actor, 'created_by': actor, 'category': category,
                                         'on_behalf': not permissions.is_client(actor)})
        if requirement.submitted_at is not None:
            raise WorkError('These photos were already sent. Start a new upload to send more.')
        if requirement.client_id != client.pk or requirement.submitted_by_id != actor.pk:
            permissions.denied(actor, MODULE, 'create', detail='batch belongs to someone else')
        if requirement.tasks.count() >= MAX_FILES_PER_REQUIREMENT:
            raise WorkError(f'One submission can hold {MAX_FILES_PER_REQUIREMENT} photos. Send these, then start another.')
        task = WorkTask.objects.create(requirement=requirement, client=client, category=requirement.category,
                                       title=(getattr(upload, 'name', '') or 'photo')[:255], created_by=actor)
        _store(task, processed, kind='original', label='Original', actor=actor, client_visible=True)
    return task


def _store_voice(client, requirement, task, actor, voice, visibility) -> WorkVoice:
    data, mime, ext, seconds = voice
    key = storage.voice_key(client.pk if client is not None else 'internal', ext)
    storage.get_storage().put(key, data, mime)
    return WorkVoice.objects.create(requirement=requirement, task=task, author=actor, storage_key=key, mime_type=mime,
                                     size=len(data), seconds=seconds, visibility=visibility)


def add_draft_voice(*, client, actor, batch: str, upload, seconds) -> WorkVoice:
    """The client's spoken brief for a batch, sent before they press Send. One short message, kept as recorded."""
    if not batch or len(batch) > 40:
        raise WorkError('This upload is not valid. Reload the page and try again.')
    if not can_upload_for(actor, client):
        permissions.denied(actor, MODULE, 'create', detail=f'voice for client {client.pk}')
    voice = storage.check_voice(upload, seconds)
    with transaction.atomic():
        requirement, _ = Requirement.objects.get_or_create(
            batch_token=batch, defaults={'client': client, 'submitted_by': actor, 'created_by': actor,
                                         'on_behalf': not permissions.is_client(actor)})
        if requirement.submitted_at is not None:
            raise WorkError('These photos were already sent. Start a new upload to send more.')
        if requirement.client_id != client.pk or requirement.submitted_by_id != actor.pk:
            permissions.denied(actor, MODULE, 'create', detail='batch belongs to someone else')
        requirement.voices.filter(task__isnull=True).delete()          # re-recording replaces the draft message
        return _store_voice(client, requirement, None, actor, voice, 'client')


def submit(requirement, actor, note: str = '', *, auto: bool = False) -> Requirement:
    """Send the batch. Numbers are given now (so abandoned drafts leave no gaps), every photo gets its own record and
    timeline, the client's person is told, and so are HR and the owners."""
    with transaction.atomic():
        requirement = Requirement.objects.select_for_update(of=('self',)).select_related('client', 'client__owner').get(pk=requirement.pk)
        if requirement.submitted_at is not None:
            return requirement
        if not auto and requirement.submitted_by_id != actor.pk and not permissions.is_super_admin(actor):
            permissions.denied(actor, MODULE, 'create', detail='submit someone else\'s batch')
        tasks = list(requirement.tasks.order_by('id'))
        if not tasks:
            raise WorkError('Add at least one photo before sending.')
        voices = list(requirement.voices.filter(task__isnull=True))
        if not auto and len(note.strip()) < storage.MIN_NOTE and not voices:
            raise WorkError(f'Tell us what to do: write at least {storage.MIN_NOTE} characters, or record a voice message.')
        now = timezone.now()
        requirement.number = numbering.allocate_simple(REQUIREMENT_SERIES)
        requirement.note = note.strip()[:4000]
        requirement.submitted_at = now
        requirement.auto_submitted = auto
        requirement.save(update_fields=['number', 'note', 'submitted_at', 'auto_submitted', 'updated_at'])
        owner = requirement.client.owner if requirement.client.owner.is_active else None
        by = requirement.submitted_by
        who = name_of(by)
        for task in tasks:
            task.number = numbering.allocate_task_id()
            task.coordinator = owner
            task.instructions = requirement.note
            task.status_changed_at = now
            task.last_activity_at = now
            task.save(update_fields=['number', 'coordinator', 'instructions', 'status_changed_at', 'last_activity_at', 'updated_at'])
            original = task.versions.order_by('number').first()
            _event(requirement, 'uploaded', by, f'{who} uploaded {task.title} ({task.number}).', task=task, visibility='client',
                   client_summary='Photo received.', version=original, at=task.created_at)
            if requirement.note:
                _event(requirement, 'instructions', by, f'{who} added instructions.', task=task, visibility='client', field='instructions',
                       new=requirement.note)
            same = (WorkVersion.objects.filter(task__client=requirement.client, kind='original', sha256=original.sha256)
                    .exclude(task=task).select_related('task').order_by('-id').first()) if original else None
            if same is not None and same.task.number:
                _event(requirement, 'duplicate', None, f'This looks like the same file as {same.task.number}. Check it is not a duplicate.',
                       task=task, visibility='internal')
        for v in voices:
            _event(requirement, 'voice', by, f'{who} left a voice message ({v.seconds}s).', visibility='client', client_summary='Voice message received.',
                   voice=v, at=v.created_at)
        ev = _event(requirement, 'submitted', by, f'{who} sent {len(tasks)} photo{"s" if len(tasks) != 1 else ""} ({requirement.number}).',
                    visibility='client', client_summary=f'Your {len(tasks)} photo{"s were" if len(tasks) != 1 else " was"} received.')
        audit.log('work.submitted', requirement, actor=by, changes={'number': requirement.number, 'photos': len(tasks), 'client': str(requirement.client)})
        first = tasks[0]
        title = f'New photos from {requirement.client.display_name}'
        body = f'{len(tasks)} photo{"s" if len(tasks) != 1 else ""} ({requirement.number}) sent by {who}.'
        link = reverse('crm:studio_requirement', args=[requirement.pk])
        _tell(coordinators_for(first), by, title, body, first, ev, 'work_requirement', url=link)
        extra = list(users_with_role(HR_ROLE)) + list(notify.owners())
        _tell([u for u in extra if u.pk not in {c.pk for c in coordinators_for(first)}], by, title, body, first, ev, 'work_requirement_admin', url=link)
        _tell(client_users(requirement.client), by, 'We received your photos', f'{len(tasks)} photo{"s" if len(tasks) != 1 else ""} received ({requirement.number}). We will keep you updated.',
              first, ev, 'work_received', url=link)
        from . import packages
        packages.check_new(tasks)
    return requirement


# ---------------------------------------------------------------- status moves

DRAFT_MOVES = {'internal_review', 'supervisor_review', 'client_review', 'changes_internal', 'revision_requested', 'approved'}


def _seal_draft(a) -> bool:
    """Sending work for review seals the draft being made: it gets its number for good and the next upload starts the next draft.
    False when there is nothing in it."""
    if not a.versions.filter(kind='edit', draft=a.open_draft).exists():
        return False
    a.drafts_sent = a.open_draft
    return True


def _current_draft_files(a) -> list:
    """The files of the latest draft sent. Work uploaded before drafts were numbered has none, so its newest file stands in."""
    files = list(a.draft_files()) if a.drafts_sent else []
    if not files:
        latest = a.latest_edit()
        files = [latest] if latest is not None else []
    return files


def _share_draft(a, now):
    """Show the latest draft to the client: every file of it, not just the last one. Returns its first file, or None."""
    files = _current_draft_files(a)
    if not files:
        return None
    WorkVersion.objects.filter(pk__in=[v.pk for v in files]).update(client_visible=True, shared_at=now)
    return files[0]


def transition(task, to: str, actor, *, reason: str = '', note: str = '', _quiet: bool = False, evidence: dict | None = None) -> WorkTask:
    reason = (reason or '').strip()
    with transaction.atomic():
        a = _lock(task)
        frm = a.status
        allowed = moves_from(a).get(to)
        if not allowed:
            raise WorkError(f'A {noun(a)} that is "{a.stage(frm)}" cannot be moved to "{a.stage(to)}".')
        if a.archived_at:
            raise WorkError(f'This {noun(a)} was removed. Restore it first.')
        if a.awaiting_ok and to in NEEDS_OK_FIRST:
            raise WorkError(f'This {noun(a)} is waiting for a supervisor to approve it. You will be told as soon as they do.')
        kinds = actor_kinds(actor, a)
        if not (kinds & set(allowed)):
            if allowed == 'S' and 'C' in kinds:
                raise WorkError(f'This {noun(a)} needs a supervisor\'s approval. Send it to the supervisor.')
            permissions.denied(actor, MODULE, 'edit', detail=f'{a} {frm}->{to}')
        if allowed == 'S' and to in ('client_review', 'approved') and a.assignee_id == actor.pk and not permissions.is_super_admin(actor):
            raise WorkError('This is your own work, so someone else has to approve it.')
        acting_for_client = 'K' in allowed and 'K' not in kinds
        if to in REASON_NEEDED and len(reason) < 3:
            raise WorkError('Say why, in a few words, so everyone can see.')
        if acting_for_client and len(reason) < 5:
            raise WorkError('You are acting for the client. Say how they told you (a call, WhatsApp, in person).')
        now = timezone.now()
        shared = draft_file = None
        if to == 'internal_review':
            if _seal_draft(a):
                draft_file = a.versions.filter(kind='edit', draft=a.drafts_sent).order_by('number').first()
            else:
                if a.has_client_step:
                    raise WorkError('Upload the edited photo before sending it for review.' if a.category == 'photo_edit' else f'Upload Draft {a.open_draft} before sending it for review.')
                if len((note or reason).strip()) < 5:
                    raise WorkError('Write what happened in the meeting before sending it for review.' if a.is_meeting else 'Write what was done, or add a file, before sending it for review.')
        if to == 'supervisor_review' and a.has_client_step:
            from . import release
            release.require_qa(a)                       # the supervisor is shown work that has already been checked
            if a.latest_edit() is None:
                raise WorkError('There is no finished work to send to the supervisor yet.')
        if to == 'client_review':
            from . import release
            release.require_qa(a)                       # the quality check is done on the latest version first
            shared = _share_draft(a, now)
            if shared is None:
                raise WorkError('There is no edited photo to send to the client yet.' if a.category == 'photo_edit' else 'There is no finished work to send to the client yet.')
            a.client_wait_since = now
        if to == 'delivered':
            from . import release
            release.require_published(a)                # nothing goes out as delivered while publishing is still to happen
            WorkVersion.objects.filter(task=a, kind='final').update(client_visible=True, shared_at=now)     # the production files are handed over
        if to == 'approved':
            approved = _current_draft_files(a)
            if frm == 'client_review':          # a picture the client sent back one by one stays sent back, even if the rest is approved
                approved = [v for v in approved if v.decision != 'rejected'] or approved
            if approved:
                WorkVersion.objects.filter(task=a, is_final=True).update(is_final=False)
                WorkVersion.objects.filter(pk__in=[v.pk for v in approved]).update(is_final=True)
                if frm == 'client_review':          # approving the draft approves each picture in it that was not decided one by one
                    WorkVersion.objects.filter(pk__in=[v.pk for v in approved], decision='').update(decision='approved', decided_by=actor, decided_at=now)
            a.client_wait_since = None
        if to == 'revision_requested' and frm == 'client_review':
            undecided = [v.pk for v in _current_draft_files(a) if not v.decision]
            WorkVersion.objects.filter(pk__in=undecided).update(decision='rejected', decision_reason=reason[:2000], decided_by=actor, decided_at=now)
        if to == 'revision_requested':
            a.revision_count += 1
            a.client_wait_since = None
        if to == 'on_hold':
            a.resume_status = frm
        a.status = to
        a.status_changed_at = now
        a.save(update_fields=['status', 'status_changed_at', 'resume_status', 'revision_count', 'client_wait_since', 'drafts_sent', 'updated_at'])
        client_visible = to in CLIENT_SEES and a.has_client_step
        who = name_of(actor)
        label_to = a.stage(to)
        text = f'{who} moved it from "{a.stage(frm)}" to "{label_to}".'
        if frm == 'supervisor_review' and to in ('client_review', 'approved'):
            text = f'{who} approved it as supervisor. It is now "{label_to}".'
        if acting_for_client:
            text = f'{who} recorded for the client: "{STATUS_LABELS[to]}".'
        draft = draft_word(a) if to in DRAFT_MOVES else ''
        if draft:
            text = f'{text[:-1]} ({draft}).'
        line = client_line(a, to)
        if draft and line and to in ('client_review', 'approved', 'revision_requested'):
            line = f'{line[:-1]} ({draft}).'
        ev = _event(a.requirement, 'status', actor, text, task=a, visibility='client' if client_visible else 'internal',
                    client_summary=(line + (f' {reason}' if reason and to in ('clarification', 'revision_requested') else '')).strip(),
                    field='status', old=frm, new=to, reason=reason or note, version=shared or draft_file)
        audit.log('work.status', a, actor=actor, changes={'from': frm, 'to': to, 'reason': reason})
        if to in ('approved', 'revision_requested') and frm in ('client_review', 'approved', 'scheduled', 'delivered'):
            from . import release
            release.record_approval(a, actor, kinds, 'approved' if to == 'approved' else 'revision', reason, evidence)
        if to == 'editing' and a.deliverable_id:
            _start_deliverable(a, actor)
        if to == 'delivered':
            _sync_deliverable(a, actor)
        if to == 'revision_requested':
            from . import packages
            packages.check_revision(a)                  # past the included rounds: raised for a person to decide, never refused
        _timers_follow(a, frm, to, now)
        if not _quiet:
            _notify_status(a, to, actor, ev, reason)
    return a


def _sync_deliverable(a, actor):
    """Studio work that belongs to a monthly promise counts towards it when it is delivered. The promise is not closed for the person:
    they still review it and mark it delivered, so a quality check or a client approval is never skipped."""
    if not a.deliverable_id:
        return
    from crm.modules.deliverables import services as dsv
    d = a.deliverable
    done = min(d.quantity, max(d.quantity_done, d.studio_tasks.filter(status='delivered').count()))
    if done == d.quantity_done:
        return
    try:
        dsv.log_progress(d.pk, actor, done=done, note=f'{a.number} was delivered from the studio.')
    except dsv.DeliverableError:
        return                                            # the promise was already closed: nothing to update
    if done >= d.quantity and d.plan.account_owner_id != getattr(actor, 'pk', None):
        notify.notify([d.plan.account_owner], f'Studio work finished for {d.title}', body=f'{d.client.display_name}. Check it and mark it delivered.',
                      url=dsv.deliverable_url(d), event_type='deliverable_studio_done')


def _start_deliverable(a, actor):
    from crm.modules.deliverables import services as dsv
    if a.deliverable.status == 'upcoming':
        try:
            dsv.start(a.deliverable_id, actor)
        except dsv.DeliverableError:
            pass


# What a monthly promise is made of, in studio terms.
DELIVERABLE_CATEGORY = {
    'Poster': 'creative', 'Carousel': 'creative', 'Story': 'creative', 'Reel or video': 'video', 'Ad creative': 'advertisement',
    'Ad campaign': 'advertisement', 'Website update': 'website', 'SEO task': 'website', 'Email campaign': 'campaign',
}


def category_for_deliverable(d) -> str:
    return DELIVERABLE_CATEGORY.get(d.category, 'other')


PLAN_REQUEST = 'Monthly plan'     # who "asked" for a task made from a plan item with the Send to the studio button


def _plan_slots(client, category: str, on):
    """This month's plan items for this kind of studio work: together they are the month's limit."""
    from crm.models import Deliverable
    start = on.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    qs = (Deliverable.objects.filter(client=client, plan__status='active', plan_item__auto_studio=True, due_date__gte=start, due_date__lt=end)
          .exclude(status__in=('cancelled', 'skipped')).order_by('due_date', 'id'))
    return [d for d in qs if category_for_deliverable(d) == category]


def plan_allowance(client, category: str, on=None) -> dict | None:
    """How many tasks of this kind the client's plan includes this month, and how many are used. None when no plan covers it."""
    if client is None or category == 'meeting':
        return None
    on = on or india.today()
    slots = _plan_slots(client, category, on)
    if not slots:
        return None
    limit = sum(d.quantity for d in slots)
    left = sum(studio_room_for(d) for d in slots if d.is_open)
    return {'limit': limit, 'used': limit - left, 'left': left, 'month': on.strftime('%B'), 'noun': NOUNS.get(category, 'request')}


def plan_month(client, on=None) -> list[dict]:
    """Every kind of studio work the client's plan covers this month, each with its limit and how much is used."""
    if client is None:
        return []
    on = on or india.today()
    from crm.models import Deliverable
    start = on.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    kinds = {category_for_deliverable(d) for d in
             Deliverable.objects.filter(client=client, plan__status='active', plan_item__auto_studio=True, due_date__gte=start, due_date__lt=end)
             .exclude(status__in=('cancelled', 'skipped'))}
    rows = []
    for category in sorted(kinds - {'meeting'}):
        a = plan_allowance(client, category, on)
        if a:
            rows.append({**a, 'category': category, 'label': CATEGORY_LABELS.get(category, category.title())})
    return rows


def _count_against_plan(task) -> None:
    """A task made by hand takes the next free place in this month's plan, so the plan's progress follows the work."""
    from crm.models import Deliverable
    for d in _plan_slots(task.client, task.category, india.today()):
        d = Deliverable.objects.select_for_update(of=('self',)).get(pk=d.pk)
        if d.is_open and studio_room_for(d) > 0:
            WorkTask.objects.filter(pk=task.pk).update(deliverable=d)
            task.deliverable = d
            from crm.modules.deliverables import services as dsv
            dsv._event(d, 'studio', f'{task.number} counts towards this.', None)
            return


def plan_line(task) -> str:
    """One sentence for the person who just made the task: where it stands against the client's plan."""
    allowance = plan_allowance(task.client, task.category, timezone.localtime(task.created_at).date())
    if allowance is None:
        return ''
    noun_, month = allowance['noun'], allowance['month']
    if task.deliverable_id:
        return f' {noun_.capitalize()} {allowance["used"]} of {allowance["limit"]} in the {month} plan.'
    return f' The {month} plan includes {allowance["limit"]} {noun_}s and all are used, so this one is marked as an extra to decide.'


def studio_room_for(d) -> int:
    """How many more studio tasks this promise can still have: one for each unit that is not already covered."""
    live = d.studio_tasks.exclude(status='cancelled').filter(archived_at__isnull=True).count()
    return max(0, d.quantity - max(live, d.quantity_done))


def send_deliverable_to_studio(d, actor, *, system: bool = False) -> WorkTask:
    """Turn one unit of a monthly promise into a studio task, linked back to it, so the work is tracked, assigned and reviewed in the
    studio and counted against the promise when it is delivered. The client's own preferences and instructions travel with it.
    `system` is the monthly job doing it for the account owner."""
    from crm.models import Deliverable
    with transaction.atomic():
        d = Deliverable.objects.select_for_update(of=('self',)).select_related('client', 'plan', 'plan__account_owner', 'assignee').get(pk=d.pk)
        if not d.is_open:
            raise WorkError('This is already closed.')
        if studio_room_for(d) <= 0:
            raise WorkError('Every unit of this is already with the studio.')
        if not system and (permissions.is_client(actor) or not can_upload_for(actor, d.client)):
            permissions.denied(actor, MODULE, 'create', detail=f'studio task for deliverable {d.pk}')
        text = ' '.join(x for x in (d.instructions, d.preferences) if x).strip() or f'{d.title} for {d.client.display_name}, due {d.due_date:%d %b %Y}.'
        if len(text) < storage.MIN_NOTE:
            text = f'{d.title}: {text}'.ljust(storage.MIN_NOTE, '.')
        req = create_requirement(client=d.client, actor=actor, category=category_for_deliverable(d), title=d.title, description=text[:4000],
                                 preferred_deadline=d.due_date, source='other', requested_by=PLAN_REQUEST, deliverable=d, skip_brief=True, system=system)
        task = req.tasks.get()
        from crm.modules.deliverables import services as dsv
        dsv._event(d, 'studio', f'Sent to the studio as {task.number}.', None if system else actor)
    return task


def send_all_to_studio(d, actor, *, system: bool = False) -> list:
    """Every unit that is not with the studio yet."""
    made = []
    while studio_room_for(d) > 0 and len(made) < MAX_FILES_PER_REQUIREMENT:
        made.append(send_deliverable_to_studio(d, actor, system=system))
    if not made:
        raise WorkError('Every unit of this is already with the studio.')
    return made


def _notify_status(a, to, actor, ev, reason):
    coords = coordinators_for(a)
    editor = [a.assignee] if a.assignee_id else []
    clients = clients_of(a)
    name = a.number
    photo, n = a.category == 'photo_edit', noun(a)
    if to == 'clarification':
        _tell(clients, actor, f'A question about {name}', reason or 'We need a little more information.', a, ev, 'work_question')
    elif to == 'editing':
        _tell(clients, actor, f'Editing started on {name}' if photo else f'Work started on {name}',
              'Our editor has started working on your photo.' if photo else f'We have started working on your {n}.', a, ev, 'work_editing')
    elif to == 'internal_review':
        title = f'{name} is ready for internal review'
        if a.is_engineering:
            title = f'{name}: the test results are ready to review' if a.category == 'qa' else f'{name} is ready for testing'
        _tell(coords, actor, title, f'{name_of(a.assignee)} finished the {"edit" if photo else n}.', a, ev, 'work_review', level='warning')
    elif to == 'supervisor_review':
        _tell(supervisors_for(a), actor, f'{name} is waiting for your approval', f'{a.title}. {a.client_name}. Sent by {name_of(actor)}.', a, ev, 'work_supervisor', level='warning')
    elif to == 'approved' and not a.has_client_step:
        _tell(coords + editor, actor, f'{name} is completed', f'{a.title}. Approved by {name_of(actor)}.', a, ev, 'work_approved')
    elif to == 'changes_internal':
        _tell(editor + (coords if ev.old_value == 'supervisor_review' else []), actor,
              f'{a.stage(to)}: {name}' if a.is_engineering else f'Changes needed on {name}', reason, a, ev, 'work_changes')
    elif to == 'client_review':
        _tell(clients, actor, 'Your edited photo is ready' if photo else f'Your {n} is ready', f'{name} is ready for you to review. Approve it or ask for a change.', a, ev, 'work_ready')
    elif to == 'revision_requested':
        _tell(coords + editor, actor, f'{a.client.display_name} asked for a revision on {name}', reason, a, ev, 'work_revision', level='warning')
        _tell(clients, actor, 'Revision requested', f'We have your request for {name}.', a, ev, 'work_revision_client')
    elif to == 'revision_in_progress':
        _tell(clients, actor, f'Revision started on {name}', 'We are making the changes you asked for.', a, ev, 'work_editing')
    elif to == 'approved':
        nxt = ('Deliver it to the client.' if a.category in NO_PRODUCTION else 'Upload the production files next, then it can be delivered.')
        _tell(coords + editor, actor, f'{name} approved by {a.client.display_name}', nxt, a, ev, 'work_approved')
        _tell(clients, actor, 'Final photo approved' if photo else f'Your {n} is approved', f'{name} is approved.', a, ev, 'work_approved_client')
    elif to == 'delivered':
        _tell(clients, actor, 'Your final photo is ready to download' if photo else f'Your {n} has been delivered', f'{name} has been delivered.', a, ev, 'work_delivered')
        _tell(editor, actor, f'{name} delivered', '', a, ev, 'work_delivered_team')
    elif to in ('on_hold', 'cancelled'):
        _tell(editor + clients, actor, f'{name} is {STATUS_LABELS[to].lower()}', reason, a, ev, f'work_{to}')


def resume(task, actor, reason: str = '') -> WorkTask:
    """Take a photo off hold and put it back where it was."""
    with transaction.atomic():
        a = _lock(task)
        if a.status != 'on_hold':
            raise WorkError(f'Only a {noun(a)} on hold can be resumed.')
        if not is_coordinator(actor, a):
            permissions.denied(actor, MODULE, 'edit', detail=f'resume {a}')
        to = a.resume_status if a.resume_status in STATUS_LABELS and a.resume_status not in ('on_hold',) + RETIRED_STATUSES else 'new'
        now = timezone.now()
        a.status, a.resume_status, a.status_changed_at = to, '', now
        a.save(update_fields=['status', 'resume_status', 'status_changed_at', 'updated_at'])
        ev = _event(a.requirement, 'status', actor, f'{name_of(actor)} resumed it: back to "{a.stage(to)}".', task=a,
                    visibility='client', client_summary=f'The {noun(a)} is moving again.', field='status', old='on_hold', new=to, reason=reason)
        audit.log('work.status', a, actor=actor, changes={'from': 'on_hold', 'to': to})
        _tell([a.assignee] if a.assignee_id else [], actor, f'{a.number} is back in progress', reason, a, ev, 'work_resumed')
    return a


# ---------------------------------------------------------------- coordinator controls: people, dates, instructions

def _changed(a, actor, kind, field, label, old, new, reason, *, visibility='internal', client_text=''):
    return _event(a.requirement, kind, actor, f'{name_of(actor)} changed {label} from "{old or "nothing"}" to "{new or "nothing"}".',
                  task=a, visibility=visibility, client_summary=client_text, field=field, old=old, new=new, reason=reason)


def assignable(user, task):
    """Who this person can give this task to: anyone on the team who works tasks, whatever kind of task it is."""
    return assignees_for(task.category, internal=True)


def assign(task, editor, actor, *, deadline=None, priority: str | None = None, reason: str = '') -> WorkTask:
    """Give a task to someone (or move it to another person). Priority and deadline can be set at the same time."""
    with transaction.atomic():
        a = _lock(task)
        if not is_coordinator(actor, a):
            permissions.denied(actor, MODULE, 'assign', detail=f'assign {a}')
        if not permissions.has_perm(actor, MODULE, 'assign'):
            permissions.denied(actor, MODULE, 'assign')
        if a.archived_at or a.status in DONE or a.status == 'on_hold':
            raise WorkError(f'This {noun(a)} cannot be assigned right now.')
        if editor is None or not assignable(actor, a).filter(pk=editor.pk).exists():
            raise WorkError('Choose someone on the team who works on tasks.')
        previous = a.assignee
        first = previous is None
        waiting = a.status in ('new', 'ready', 'clarification')          # assigning moves it on, even to the person who had it before
        if previous is not None and previous.pk == editor.pk and deadline is None and priority is None and not waiting:
            raise WorkError(f'{name_of(editor)} already has this {noun(a)}.')
        now = timezone.now()
        a.assignee = editor
        if previous is None or previous.pk != editor.pk or waiting:
            a.assigned_by, a.assigned_at = actor, now
        if a.status in ('new', 'ready', 'clarification'):
            frm = a.status
            a.status, a.status_changed_at = 'assigned', now
        else:
            frm = None
        a.save(update_fields=['assignee', 'assigned_by', 'assigned_at', 'status', 'status_changed_at', 'updated_at'])
        if previous is not None and previous.pk != editor.pk:
            _stop(WorkTime.objects.filter(task=a, user=previous, source='auto', ended_at__isnull=True), timezone.now())
        ev = _changed(a, actor, 'assignment', 'assignee', 'who is doing it', name_of(previous) if previous else '', name_of(editor), reason)
        if a.awaiting_ok and is_supervisor(actor, a):              # a supervisor who chooses who does it has accepted the task
            _clear_ok(a, actor)
        if frm:
            _event(a.requirement, 'status', actor, f'{name_of(actor)} moved it from "{a.stage(frm)}" to "{a.stage("assigned")}".', task=a,
                   field='status', old=frm, new='assigned', reason=reason)
        audit.log('work.assigned', a, actor=actor, changes={'assignee': str(editor), 'previous': str(previous) if previous else '', 'reason': reason})
    if priority and priority != a.priority:
        set_priority(a, actor, priority, reason=reason, _notify=False)
    if deadline is not None and deadline != a.deadline:
        set_deadline(a, actor, deadline, reason=reason, _notify=False)
    a.refresh_from_db()
    title = f'New {noun(a)} assigned: {a.number}' if first else f'{a.number} was assigned to you'
    body = f'{a.client_name}. Due {a.deadline:%d %b}.' if a.deadline else a.client_name
    if a.is_meeting and a.meeting_at:
        body = f'{a.title}. {_when_text(a.meeting_at)}' + (f', {a.meeting_place}' if a.meeting_place else '') + '.'
    _tell([editor], actor, title, body, a, ev, 'work_assigned')
    if previous is not None and previous.pk != editor.pk:
        _tell([previous], actor, f'{a.number} was moved to {name_of(editor)}', reason, a, ev, 'work_reassigned')
    return a


def _clear_ok(a, actor):
    a.awaiting_ok = False
    a.save(update_fields=['awaiting_ok', 'updated_at'])
    audit.log('work.creation_approved', a, actor=actor, changes={})
    return _event(a.requirement, 'creation_approved', actor, f'{name_of(actor)} approved this {noun(a)}. Work can start.', task=a)


def approve_creation(task, actor) -> WorkTask:
    """A supervisor says yes, this is a task we want done. The person it was given to can start."""
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'S', 'approve a new task')
        if not a.awaiting_ok:
            raise WorkError(f'This {noun(a)} is already approved.')
        if a.archived_at or a.status == 'cancelled':
            raise WorkError(f'This {noun(a)} is closed.')
        ev = _clear_ok(a, actor)
        people = {u.pk: u for u in [a.assignee, a.assigned_by, a.created_by, *coordinators_for(a)] if u is not None}
    _tell(people.values(), actor, f'{a.number} is approved', f'{a.title}. Work can start.', a, ev, 'work_creation_approved')
    return a


def decline_creation(task, actor, reason: str) -> WorkTask:
    """A supervisor says no. The task is cancelled with their reason; if it is ever reopened it asks for approval again."""
    reason = (reason or '').strip()
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'S', 'decline a new task')
        if not a.awaiting_ok or a.status == 'cancelled':
            raise WorkError(f'This {noun(a)} is not waiting for approval.')
        if len(reason) < 3:
            raise WorkError('Say why, in a few words, so everyone can see.')
        frm = a.status
        a.status, a.status_changed_at = 'cancelled', timezone.now()
        a.save(update_fields=['status', 'status_changed_at', 'updated_at'])
        ev = _event(a.requirement, 'status', actor, f'{name_of(actor)} declined this {noun(a)}.', task=a, field='status', old=frm, new='cancelled', reason=reason)
        audit.log('work.creation_declined', a, actor=actor, changes={'reason': reason})
        people = {u.pk: u for u in [a.assignee, a.assigned_by, a.created_by, *coordinators_for(a)] if u is not None}
    _tell(people.values(), actor, f'{a.number} was declined', reason, a, ev, 'work_creation_declined', level='warning')
    return a


def _when_text(value) -> str:
    return timezone.localtime(value).strftime('%d %b, %I:%M %p').replace(', 0', ', ')


def set_needs_approval(task, actor, on: bool, *, reason: str = '') -> WorkTask:
    """Switch the supervisor's approval on or off for one task. Only a supervisor or an administrator may, or it would be no check at all."""
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'S', 'supervisor approval')
        if a.needs_approval == on:
            return a
        if not on and a.status == 'supervisor_review':
            raise WorkError('This is waiting for approval now. Approve it or send it back first.')
        a.needs_approval = on
        a.save(update_fields=['needs_approval', 'updated_at'])
        ev = _event(a.requirement, 'approval_rule', actor, f'{name_of(actor)} {"turned on" if on else "turned off"} supervisor approval for this {noun(a)}.',
                    task=a, field='needs_approval', new='on' if on else 'off', reason=reason)
        audit.log('work.needs_approval', a, actor=actor, changes={'on': on})
    _tell(coordinators_for(a), actor, f'Supervisor approval {"is now needed" if on else "is no longer needed"} on {a.number}', reason, a, ev, 'work_supervisor')
    return a


def set_meeting(task, actor, when, place: str) -> WorkTask:
    """Move a meeting to another time or place. The deadline follows the day of the meeting."""
    place = (place or '').strip()[:300]
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'C', 'meeting time')
        if not a.is_meeting:
            raise WorkError('Only a meeting has a time and place.')
        if a.status in DONE:
            raise WorkError('This meeting is finished.')
        if when is None:
            raise WorkError('Choose the date and time of the meeting.')
        if when == a.meeting_at and place == a.meeting_place:
            return a
        if when != a.meeting_at and timezone.localtime(when).date() < india.today():
            raise WorkError('Choose a day that is today or later.')
        old = _when_text(a.meeting_at) if a.meeting_at else ''
        a.meeting_at, a.meeting_place, a.deadline = when, place, timezone.localtime(when).date()
        a.save(update_fields=['meeting_at', 'meeting_place', 'deadline', 'updated_at'])
        new = _when_text(when) + (f', {place}' if place else '')
        ev = _changed(a, actor, 'meeting', 'meeting', 'the meeting', old, new, '')
        audit.log('work.meeting', a, actor=actor, changes={'when': str(when), 'place': place})
    if a.assignee_id:
        _tell([a.assignee], actor, f'The meeting {a.number} has changed', f'{a.title}. {new}.', a, ev, 'work_deadline')
    return a


def record_test_result(task, actor, result: str, note: str = '') -> WorkTask:
    """A QA task: the outcome of the latest test run, by the tester or the coordinator. Each run is kept in the timeline."""
    from crm.models.work import TEST_RESULTS
    labels = dict(TEST_RESULTS)
    note = (note or '').strip()[:1000]
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'CE', 'test result')
        if a.category != 'qa':
            raise WorkError('Only a QA task has a test result.')
        if result not in labels:
            raise WorkError('Choose Passed, Failed or Blocked.')
        if result != 'passed' and not note:
            raise WorkError('Write what failed or what is blocking the test.')
        a.test_result = result
        a.save(update_fields=['test_result', 'updated_at'])
        ev = _event(a.requirement, 'test_result', actor, f'{name_of(actor)} recorded the test: {labels[result]}.' + (f' {note}' if note else ''),
                    task=a, field='test_result', new=result, reason=note)
        audit.log('work.test_result', a, actor=actor, changes={'result': result})
    people = [u for u in (a.coordinator, a.assignee) if u is not None and u.pk != actor.pk]
    if people:
        _tell(people, actor, f'{a.number} test: {labels[result]}', f'{a.title}.' + (f' {note}' if note else ''), a, ev, 'work_test')
    return a


def assign_many(tasks, editor, actor, *, deadline=None, priority=None, reason='') -> int:
    n = 0
    for task in tasks:
        try:
            assign(task, editor, actor, deadline=deadline, priority=priority, reason=reason)
            n += 1
        except (WorkError, PermissionDenied):
            continue
    return n


def set_priority(task, actor, priority: str, *, reason: str = '', _notify: bool = True) -> WorkTask:
    if priority not in dict(PRIORITIES):
        raise WorkError('Choose a priority.')
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'C', 'priority')
        if a.priority == priority:
            return a
        old = a.priority
        a.priority = priority
        a.save(update_fields=['priority', 'updated_at'])
        ev = _changed(a, actor, 'priority', 'priority', 'the priority', dict(PRIORITIES)[old], dict(PRIORITIES)[priority], reason)
        audit.log('work.priority', a, actor=actor, changes={'from': old, 'to': priority})
    if _notify and a.assignee_id:
        _tell([a.assignee], actor, f'Priority changed on {a.number}', f'Now {dict(PRIORITIES)[priority].lower()}.', a, ev, 'work_priority')
    return a


def set_deadline(task, actor, deadline, *, reason: str = '', _notify: bool = True) -> WorkTask:
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'C', 'deadline')
        if deadline == a.deadline:
            return a
        if deadline is not None and deadline < india.today() and a.deadline != deadline:
            raise WorkError('Choose a deadline that is today or later.')
        old = a.deadline
        a.deadline = deadline
        a.save(update_fields=['deadline', 'updated_at'])
        ev = _changed(a, actor, 'deadline', 'deadline', 'the deadline', f'{old:%d %b %Y}' if old else '', f'{deadline:%d %b %Y}' if deadline else '',
                      reason, visibility='client', client_text=(f'Expected by {deadline:%d %b %Y}.' if deadline else 'The expected date was cleared.'))
        audit.log('work.deadline', a, actor=actor, changes={'from': str(old or ''), 'to': str(deadline or '')})
    if _notify and a.assignee_id:
        _tell([a.assignee], actor, f'Deadline changed on {a.number}', f'Now {deadline:%d %b %Y}.' if deadline else 'Deadline removed.', a, ev, 'work_deadline')
    return a


def set_instructions(task, actor, text: str, *, internal: bool = False, reason: str = '') -> WorkTask:
    text = (text or '').strip()[:4000]
    if internal:
        # what the team writes for itself is a coordinator note, kept in its history like every other note
        if not text:
            return task
        previous = (WorkNote.objects.filter(task=task, kind='coordinator', shared=False, replaced_by__isnull=True).order_by('-id').first())
        add_note(task, actor, 'coordinator', text, replaces=previous)
        return WorkTask.objects.get(pk=task.pk)
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'C', 'instructions')
        old = a.instructions
        if old == text:
            return a
        a.instructions = text
        a.save(update_fields=['instructions', 'updated_at'])
        ev = _changed(a, actor, 'instructions', 'instructions', 'the instructions', old, text, reason, visibility='client',
                      client_text='The instructions were updated.')
        audit.log('work.instructions', a, actor=actor, changes={'field': 'instructions', 'reason': reason})
    if a.assignee_id:
        _tell([a.assignee], actor, f'New instructions on {a.number}', text[:200], a, ev, 'work_instructions')
    _tell(clients_of(a), actor, f'Instructions updated for {a.number}', f'We updated what we will do for your {noun(a)}.', a, ev, 'work_instructions_client')
    return a


def set_coordinator(task, user, actor, reason: str = '') -> WorkTask:
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'C', 'coordinator')
        old = a.coordinator
        if user is not None and (not user.is_active or permissions.is_client(user)):
            raise WorkError('Choose someone from the sales team.')
        a.coordinator = user
        a.save(update_fields=['coordinator', 'updated_at'])
        ev = _changed(a, actor, 'coordinator', 'coordinator', 'the coordinator', name_of(old) if old else '', name_of(user) if user else '', reason)
    _tell([user] if user else [], actor, f'{a.number} is now yours to coordinate', a.client_name, a, ev, 'work_coordinator')
    return a


# ---------------------------------------------------------------- the message people paste into WhatsApp

def share_message(task, link: str) -> str:
    """The task as a few lines ready to paste into WhatsApp. Only what is on the task itself: no team notes, no comments.
    The link still needs a CRM login."""
    lines = [f'*{task.number}: {task.title}*', f'Type: {CATEGORY_LABELS.get(task.category, task.category)}']
    lines.append(f'Client: {task.client.display_name}' if task.client_id else 'Internal task')
    lines.append(f'Assigned to: {name_of(task.assignee) if task.assignee_id else "Not assigned yet"}')
    if task.is_meeting and task.meeting_at:
        lines.append(f'When: {_when_text(task.meeting_at)}')
        if task.meeting_place:
            lines.append(f'Where: {task.meeting_place}')
    elif task.deadline:
        lines.append(f'Due: {task.deadline:%d %b}')
    lines.append(f'Priority: {task.get_priority_display()}')
    lines.append(f'Status: {task.status_label}')
    details = (task.instructions or '').strip()
    if details:
        lines += ['', 'Details:', details if len(details) <= 700 else details[:700].rstrip() + '…']
    lines += ['', f'Open: {link}']
    return '\n'.join(lines)


# ---------------------------------------------------------------- comments

def comment(task, actor, body: str = '', *, visibility: str = 'internal', voice=None, files=(), daylog: bool = False) -> WorkEvent:
    """A message on the task: written, spoken (`voice` is the checked recording from storage.check_voice), with pictures, or any mix.
    The pictures are kept as references of the task, tied to the message, and seen by whoever can read the message. `daylog` marks a
    team member's message as their work on the task for the day: it is shown as "Today's work" here and in their day's activity log."""
    body = (body or '').strip()
    files = [f for f in (files or ()) if f]
    if len(files) > MAX_POST_FILES:
        raise WorkError(f'Send at most {MAX_POST_FILES} pictures with one message.')
    if voice is None and not files and len(body) < 2:
        raise WorkError('Write your comment first.')
    pictures = [(storage.process(f), getattr(f, 'name', '')) for f in files]       # checked before anything is saved
    with transaction.atomic():
        a = _lock(task)
        kinds = actor_kinds(actor, a)
        if not kinds and not (tasks_for(actor).filter(pk=a.pk).exists() and permissions.has_perm(actor, MODULE, 'view')):
            permissions.denied(actor, MODULE, 'view', detail=f'comment on {a}')
        is_client = 'K' in kinds
        if is_client:
            visibility = 'client'
        elif 'C' not in kinds or not a.has_client_step:
            visibility = 'internal'          # editors and other staff speak to the team, not to the client
        if pictures:
            _upload_rights(a, actor, 'reference')
        v = _store_voice(a.client, a.requirement, a, actor, voice, visibility) if voice is not None else None
        who = name_of(actor)
        pics = f'{len(pictures)} picture{"s" if len(pictures) != 1 else ""}'
        text = f'{who}: {body}' if body else (f'{who} left a voice message ({v.seconds}s).' if v else f'{who} sent {pics}.')
        extras = ([f'a voice message, {v.seconds}s'] if body and v else []) + ([pics] if pictures and (body or v) else [])
        if extras:
            text = f'{text} (with {" and ".join(extras)})'
        kind = 'voice' if (v and not body and not pictures) else 'comment'
        if daylog and not is_client and body:
            kind = 'daylog'
        ev = _event(a.requirement, kind, actor, text, task=a, visibility=visibility,
                    new=body[:2000], voice=v, client_summary=text if visibility == 'client' else '')
        for processed, name in pictures:
            _store(task=a, processed=processed, kind='reference', label='Reference', actor=actor,
                   client_visible=visibility == 'client' and a.has_client_step, name=name, post=ev)
        if is_client and a.status == 'clarification':
            old = a.status
            a.status, a.status_changed_at = 'new', timezone.now()
            a.save(update_fields=['status', 'status_changed_at', 'updated_at'])
            _event(a.requirement, 'status', actor, f'{name_of(actor)} replied, so it moved from "Clarification required" to "New submission".',
                   task=a, visibility='client', client_summary='We received your reply.', field='status', old=old, new='new')
        audit.log('work.comment', a, actor=actor, changes={'visibility': visibility, 'voice': bool(v), 'pictures': len(pictures)})
    preview = body[:200] or ('Voice message' if v else pics.capitalize())
    if is_client:
        _tell(coordinators_for(a) + ([a.assignee] if a.assignee_id else []), actor, f'{a.client.display_name} commented on {a.number}', preview, a, ev, 'work_comment', level='warning')
    elif visibility == 'client':
        _tell(clients_of(a), actor, f'A message about {a.number}', preview, a, ev, 'work_comment_client')
    else:
        _tell(([a.assignee] if a.assignee_id else []) + coordinators_for(a), actor, f'Note on {a.number}', preview, a, ev, 'work_note')
    return ev


# ---------------------------------------------------------------- the conversation: every update step by step, each one shareable
#
# The task's timeline read as a conversation. Messages (written, spoken, with pictures) are bubbles; the steps that matter (a draft sent
# with its pictures, a picture approved or sent back, changes asked, approval, delivery) are cards; everything else is a quiet line.
# Every message and card has a WhatsApp share. What the client can see gets a private link that opens without signing in (pictures
# watermarked, nothing team-only); a team-only update gets the task's own link, which needs signing in.

MAX_POST_FILES = 10
CARD_MOVES = ('internal_review', 'client_review', 'clarification', 'revision_requested', 'approved', 'delivered')
POST_SALT = 'crm-studio-post'


MESSAGE_KINDS = ('comment', 'voice', 'daylog')     # someone speaking on the task, as opposed to a step it went through


def _look(e) -> str:
    if e.kind in MESSAGE_KINDS:
        return 'message'
    if e.kind in ('image_decision', 'version') or (e.kind == 'status' and e.new_value in CARD_MOVES):
        return 'card'
    return 'line'


def thread_for(user, task, *, base: str = '', public: bool = False) -> list:
    """The task's updates in order, each with the pictures that belong to it and, when `base` (the site address) is given, its share.
    `public` is the view of someone holding a shared link: exactly what the client sees."""
    client = public or permissions.is_client(user)
    events = WorkEvent.objects.filter(task=task, visibility='client') if public else events_for(user, task=task)
    events = list(events.select_related('actor', 'voice', 'version').prefetch_related('attachments'))
    versions = task.versions.filter(client_visible=True) if client else task.versions.all()
    drafts = defaultdict(list)
    for v in versions.filter(kind='edit', draft__isnull=False).order_by('number'):
        drafts[v.draft].append(v)
    for e in events:
        e.look = _look(e)
        own = e.version if e.version_id and (e.version.client_visible or not client) else None
        if e.look == 'message':
            e.files = [v for v in e.attachments.all() if v.client_visible or not client]
        elif e.kind == 'status' and e.version_id and e.new_value in ('internal_review', 'client_review'):
            e.files = drafts.get(e.version.draft) or ([own] if own else [])
        elif e.kind in ('image_decision', 'version') and own:
            e.files = [own]
        else:
            e.files = []
        e.body = e.new_value if e.look == 'message' else ''
        e.share = share_for(e, task, base) if base and shareable(e) else None
    return events


def shareable(e) -> bool:
    return e.task_id is not None and _look(e) != 'line'


def is_public(e, task) -> bool:
    return e.visibility == 'client' and task.has_client_step


def post_token(e) -> str:
    return signing.Signer(salt=POST_SALT).sign(str(e.pk))


def post_from_token(token: str):
    """The update behind a shared link, or None when the link is wrong or the update is no longer for outside eyes."""
    try:
        pk = int(signing.Signer(salt=POST_SALT).unsign(token or ''))
    except (signing.BadSignature, ValueError):
        return None
    e = WorkEvent.objects.select_related('task', 'task__client', 'voice').filter(pk=pk).first()
    if e is None or e.task is None or not shareable(e) or not is_public(e, e.task):
        return None
    if e.task.archived_at or e.task.status == 'cancelled':
        return None
    return e


def share_link(e, task, base: str) -> str:
    if is_public(e, task):
        return base + reverse('crm:studio_public_post', args=[post_token(e)])
    return f'{base}{url_for(task)}#ev-{e.pk}'


def share_text(e, task, link: str) -> str:
    """The update as a WhatsApp message: the task, who said what, how many pictures, and the link."""
    public = is_public(e, task)
    body = (e.new_value or '').strip() if e.kind in MESSAGE_KINDS else ''
    if e.kind in MESSAGE_KINDS:
        line = f'{e.actor_name}: {body}' if body else (f'{e.actor_name} sent a voice message.' if e.voice_id else f'{e.actor_name} sent pictures.')
    else:
        line = e.text_for_client if public else e.summary
    if e.reason and e.kind == 'status' and e.new_value in ('revision_requested', 'clarification') and e.reason not in line:
        line = f'{line}\n{e.reason}'
    if len(line) > 700:
        line = line[:700].rstrip() + '…'
    lines = [f'*{task.number}: {task.title}*', line]
    if e.voice_id and e.voice:
        lines.append(f'Voice message ({e.voice.seconds}s)')
    pictures = sum(1 for v in getattr(e, 'files', []) if v.is_image)
    if pictures:
        lines.append(f'{pictures} picture{"s" if pictures != 1 else ""}')
    lines += ['', ('See it here: ' if public else 'Open (sign in): ') + link]
    return '\n'.join(lines)


def share_for(e, task, base: str) -> dict:
    from urllib.parse import quote
    link = share_link(e, task, base)
    return {'link': link, 'public': is_public(e, task), 'wa': 'https://wa.me/?text=' + quote(share_text(e, task, link))}


# ---------------------------------------------------------------- questions: asked by the person doing the work, answered by the team or the client

def can_ask(user, task) -> bool:
    """Anyone on the team who is part of this task: the person doing it, a coordinator, a supervisor. Open until the work is delivered,
    so questions can still be asked while the production files are being made."""
    if task.archived_at or task.status in ('delivered', 'cancelled'):
        return False
    return bool(actor_kinds(user, task) & {'E', 'C', 'S'})


def can_answer(user, question) -> bool:
    """A team question is answered by a coordinator or supervisor; a question for the client by the client, or by a coordinator who
    heard the answer from them. The person who asked closes it instead."""
    kinds = actor_kinds(user, question.task)
    if question.audience == 'client':
        return bool(kinds & {'K', 'C'})
    return bool(kinds & {'C', 'S'}) and (question.asked_by_id != user.pk or permissions.is_super_admin(user))


def questions_for(user, task):
    qs = task.questions.select_related('asked_by', 'answered_by')
    if permissions.is_client(user):
        qs = qs.filter(audience='client')
    return qs


def ask_question(task, actor, body: str, *, audience: str = 'team') -> WorkQuestion:
    body = (body or '').strip()
    if len(body) < 5:
        raise WorkError('Write your question first.')
    if audience not in ('team', 'client'):
        raise WorkError('Choose who the question is for.')
    with transaction.atomic():
        a = _lock(task)
        if not can_ask(actor, a):
            permissions.denied(actor, MODULE, 'edit', detail=f'ask a question on {a}')
        if audience == 'client' and not a.has_client_step:
            raise WorkError(f'This {noun(a)} has no client to ask.')
        q = WorkQuestion.objects.create(task=a, audience=audience, body=body[:2000], asked_by=actor)
        to_client = audience == 'client'
        ev = _event(a.requirement, 'question', actor, f'{name_of(actor)} asked {"the client" if to_client else "the team"}: {body[:300]}', task=a,
                    visibility='client' if to_client else 'internal', client_summary=f'A question for you: {body[:300]}' if to_client else '', new=body[:2000])
        audit.log('work.question', a, actor=actor, changes={'audience': audience})
    team = coordinators_for(a) + ([a.supervisor] if a.supervisor_id else []) + ([a.assignee] if a.assignee_id else [])
    if to_client:
        _tell(clients_of(a), actor, f'A question about {a.number}', body[:200], a, ev, 'work_question')
        _tell(coordinators_for(a), actor, f'{name_of(actor)} asked the client a question on {a.number}', body[:200], a, ev, 'work_note')
    else:
        _tell(team, actor, f'Question on {a.number}', body[:200], a, ev, 'work_question_team', level='warning')
    return q


def answer_question(question, actor, answer: str, *, files=None) -> WorkQuestion:
    """Answer once. Files sent with the answer are kept on the task as references: seen by the client when the question was theirs."""
    answer = (answer or '').strip()
    files = list(files or [])
    if len(answer) < 2 and not files:
        raise WorkError('Write your answer, or add a file.')
    task = question.task
    if not can_answer(actor, question):
        permissions.denied(actor, MODULE, 'edit', detail=f'answer question {question.pk}')
    if not question.is_open:
        raise WorkError('This question was already answered.')
    for f in files[:10]:                         # stored first: a file that is refused leaves the question open
        upload_version(task, actor, f, kind='reference', note=f'With the answer to: {question.body[:120]}', share=question.audience == 'client')
    with transaction.atomic():
        a = _lock(task)
        q = WorkQuestion.objects.select_for_update().get(pk=question.pk)
        if not q.is_open:
            raise WorkError('This question was already answered.')
        q.answer, q.answered_by, q.answered_at = answer[:2000], actor, timezone.now()
        q.save(update_fields=['answer', 'answered_by', 'answered_at'])
        on_behalf = q.audience == 'client' and 'K' not in actor_kinds(actor, a)
        extra = f' ({len(files)} file{"s" if len(files) != 1 else ""} added)' if files else ''
        who = f'{name_of(actor)} answered for the client' if on_behalf else f'{name_of(actor)} answered'
        ev = _event(a.requirement, 'answer', actor, f'{who}: {answer[:300] or "see the files"}{extra}', task=a,
                    visibility='client' if q.audience == 'client' else 'internal',
                    client_summary=(f'Answered: {answer[:300] or "see the files"}{extra}' if q.audience == 'client' else ''), old=q.body[:2000], new=answer[:2000])
        audit.log('work.answer', a, actor=actor, changes={'question': q.pk, 'files': len(files), 'on_behalf': on_behalf})
    people = [q.asked_by] + ([a.assignee] if a.assignee_id and a.assignee_id != q.asked_by_id else [])
    _tell(people, actor, f'Your question on {a.number} was answered', answer[:200] or 'Files were added.', a, ev, 'work_answer')
    return q


def close_question(question, actor) -> WorkQuestion:
    """The person who asked no longer needs an answer."""
    with transaction.atomic():
        q = WorkQuestion.objects.select_for_update().select_related('task').get(pk=question.pk)
        if q.asked_by_id != actor.pk and not is_coordinator(actor, q.task):
            permissions.denied(actor, MODULE, 'edit', detail=f'close question {q.pk}')
        if not q.is_open:
            return q
        q.answered_by, q.answered_at, q.closed_without_answer = actor, timezone.now(), True
        q.save(update_fields=['answered_by', 'answered_at', 'closed_without_answer'])
        _event(q.task.requirement, 'answer', actor, f'{name_of(actor)} closed the question: it is no longer needed.', task=q.task,
               visibility='client' if q.audience == 'client' else 'internal', client_summary='The question is no longer needed.' if q.audience == 'client' else '')
    return q


def allow_more_drafts(task, actor, reason: str) -> WorkTask:
    """A supervisor lets the work go past its last draft, one draft at a time, and says why."""
    reason = (reason or '').strip()
    if len(reason) < 3:
        raise WorkError('Say why another draft is needed.')
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'S', 'allow another draft')
        old = a.draft_limit
        a.draft_limit = old + 1
        a.save(update_fields=['draft_limit', 'updated_at'])
        ev = _changed(a, actor, 'drafts', 'draft_limit', 'the most drafts allowed', old, a.draft_limit, reason)
        audit.log('work.draft_limit', a, actor=actor, changes={'from': old, 'to': a.draft_limit, 'reason': reason})
    _tell([a.assignee] if a.assignee_id else [], actor, f'Another draft is allowed on {a.number}', reason, a, ev, 'work_instruction')
    return a


def voice_visible_to(user, voice) -> bool:
    """Who may hear a voice message: the people who may see the photo or batch it belongs to. A client never hears team-only ones,
    and a message still in a draft is only for the person recording it."""
    requirement = voice.requirement
    if requirement.submitted_at is None:
        return voice.author_id == user.pk
    if permissions.is_client(user) and voice.visibility != 'client':
        return False
    return requirements_for(user).filter(pk=requirement.pk).exists() if voice.task_id is None else tasks_for(user).filter(pk=voice.task_id).exists()


# ---------------------------------------------------------------- versions: drafts, references and production files
#
# The person doing the work sends **drafts**: Draft 1, Draft 2... each one made of one or more files and sent for review once. A draft that
# was sent is sealed: nothing more is added to it, and the same file cannot come back as a later draft. After `draft_limit` drafts (six
# unless a supervisor allows more) no new draft can be started. The client sees draft pictures with a watermark. Once a draft is approved
# the **production files** are added (clean, full quality); the client gets them, and the approved draft without the watermark, on delivery.
# **References** can come from anyone on the task: the client, the coordinator, the supervisor and the person doing the work.

UPLOAD_KINDS = ('edit', 'reference', 'final')
WORK_STAGES = ('editing', 'revision_in_progress', 'changes_internal')      # a draft is being made
PRODUCTION_STAGES = ('approved', 'scheduled')                              # the approved draft is turned into the production files


def draft_word(a) -> str:
    return f'Draft {a.drafts_sent}' if a.drafts_sent else ''


def _upload_rights(a, actor, kind: str) -> set:
    """Who may add what, and when. Never touches the original."""
    if kind not in UPLOAD_KINDS:
        raise WorkError('Choose what kind of file this is.')
    kinds = actor_kinds(actor, a)
    if a.archived_at:
        raise WorkError(f'This {noun(a)} was removed. Restore it first.')
    if kind == 'edit':
        if not kinds & {'E', 'C'}:
            permissions.denied(actor, MODULE, 'edit', detail=f'upload draft on {a}')
        if a.status not in WORK_STAGES:
            raise WorkError('Start editing first. Edited photos can only be added while the photo is being edited.' if a.category == 'photo_edit'
                            else 'Start work first. A draft can only be added while it is being worked on.')
        if a.drafts_sent >= a.draft_limit:
            raise WorkError(f'Draft {a.draft_limit} was the last draft allowed for this {noun(a)}. Ask a supervisor to allow another one.')
    elif kind == 'final':
        if not kinds & {'E', 'C'}:
            permissions.denied(actor, MODULE, 'edit', detail=f'upload production file on {a}')
        if a.status not in PRODUCTION_STAGES:
            raise WorkError('Production files are added once a draft has been approved.')
    elif not _may_add_reference(a, kinds):
        permissions.denied(actor, MODULE, 'edit', detail=f'upload reference on {a}')
    return kinds


def _may_add_reference(a, kinds) -> bool:
    """References (and pictures sent with a message): a coordinator any time, the person doing it and the client until it is finished."""
    return 'C' in kinds or bool(kinds & {'E', 'K'} and a.status not in ('delivered', 'cancelled'))


def can_attach(user, task) -> bool:
    return not task.archived_at and _may_add_reference(task, actor_kinds(user, task))


def _label_for(a, kind: str, position=None, total=None) -> str:
    """Draft 2, or Draft 2 · 1 of 3 when several files of one draft are sent together. Production file, Reference."""
    base = {'edit': f'Draft {a.open_draft}', 'final': 'Production file'}.get(kind, 'Reference')
    try:
        position, total = int(position), int(total)
    except (TypeError, ValueError):
        return base
    return f'{base} · {position} of {total}' if kind in ('edit', 'final') and 1 <= position <= total and total > 1 else base


def _visible_to_client(a, kinds, kind: str, share: bool) -> bool:
    """A draft reaches the client when it is sent to them, a production file when the work is delivered. A reference from the client is
    theirs; one from the team is shared only when the person adding it chooses so."""
    if kind != 'reference' or not a.has_client_step:
        return False
    return 'K' in kinds or bool(share)


def _same_as_earlier(a, sha256: str):
    if not sha256:
        return None
    return a.versions.filter(kind='edit', sha256=sha256, draft__lt=a.open_draft).order_by('draft').first()


def _finish_version(a, actor, kinds, v, kind: str, label: str, note: str):
    who = name_of(actor)
    client_side = 'K' in kinds and 'C' not in kinds
    shared_ref = kind == 'reference' and v.client_visible and not client_side
    ev = _event(a.requirement, 'version', actor, f'{who} uploaded {label[:1].lower() + label[1:]} ({a.number}, version {v.number}).' + (f' Note: {note}' if note else ''),
                task=a, visibility='client' if (client_side or shared_ref) else 'internal',
                client_summary='You added a file.' if client_side else ('A reference was added for you to see.' if shared_ref else ''), version=v,
                new=label, reason=note)
    audit.log('work.version', a, actor=actor, changes={'version': v.number, 'kind': kind, 'size': v.size, 'name': v.original_name, 'draft': v.draft})
    return ev


def _after_upload(a, actor, kind, v, ev, note, send_for_review):
    if kind == 'reference':
        people = [a.assignee] if a.assignee_id else []
        if 'K' in actor_kinds(actor, a) or a.assignee_id == getattr(actor, 'pk', None):
            people += coordinators_for(a)
        _tell(people, actor, f'Reference added to {a.number}', note, a, ev, 'work_reference')
    elif kind == 'final':
        _tell(coordinators_for(a), actor, f'Production files added to {a.number}', f'{a.title}. Check them and deliver.', a, ev, 'work_production')
    if v.kind == 'edit' and a.has_client_step and v.is_image:
        try:
            ensure_proof(v)                      # made now so the client's page opens quickly; made again later if this fails
        except Exception:
            logger.exception('Could not make the watermarked copy of %s', v.pk)
    if send_for_review and kind == 'edit':
        transition(a, 'internal_review', actor)


def upload_version(task, actor, upload, *, kind: str = 'edit', note: str = '', send_for_review: bool = False, position=None, total=None,
                   share: bool = False) -> WorkVersion:
    """A file for a task: a draft (the person doing it or a coordinator), a production file once a draft is approved, or a reference
    (anyone on the task). A photo is checked and given a thumbnail; a video or document is stored as it is."""
    if storage.is_big(getattr(upload, 'name', '')):
        return upload_big(task, actor, upload, kind=kind, note=note, send_for_review=send_for_review, position=position, total=total, share=share)
    processed = storage.process(upload)
    with transaction.atomic():
        a = _lock(task)
        kinds = _upload_rights(a, actor, kind)
        if kind == 'edit':
            earlier = _same_as_earlier(a, processed.sha256)
            if earlier is not None:
                raise WorkError(f'{getattr(upload, "name", "This file")} is the same file as Draft {earlier.draft}, which was already sent. Upload the changed version.')
        label = _label_for(a, kind, position, total)
        v = _store(task=a, processed=processed, kind=kind, label=label, actor=actor, client_visible=_visible_to_client(a, kinds, kind, share), note=note,
                   draft=a.open_draft if kind == 'edit' else None, name=getattr(upload, 'name', ''))
        ev = _finish_version(a, actor, kinds, v, kind, label, note)
    _after_upload(a, actor, kind, v, ev, note, send_for_review)
    return v


def add_task_file(task, actor, upload) -> WorkVersion:
    """One file for a task that was created a moment ago. The form sends its files one at a time, so a set of large photos never
    becomes one request too big to arrive. Nobody is notified per file: they were already told about the task."""
    name = getattr(upload, 'name', '') or 'file'
    big = storage.is_big(name)
    if big:
        mime, ext = storage.check_big(name, getattr(upload, 'size', 0), direct=False)
        data = upload.read()
        if not storage.looks_right(ext, data[:16]):
            raise storage.WorkFileError(f'{name} does not look like a {ext.upper()} file.')
    else:
        processed = storage.process(upload)
    with transaction.atomic():
        a = _lock(task)
        if a.created_by_id != actor.pk and not is_coordinator(actor, a):
            permissions.denied(actor, MODULE, 'edit', detail=f'add a file to {a}')
        if a.archived_at or a.status in DONE:
            raise WorkError(f'Files cannot be added to this {noun(a)} any more.')
        if a.versions.filter(kind='reference').count() >= MAX_FILES_PER_REQUIREMENT:
            raise WorkError(f'Add at most {MAX_FILES_PER_REQUIREMENT} files.')
        if not big:
            return _store(a, processed, kind='reference', label='Reference', actor=actor, client_visible=True)
        key = storage.big_key(a.pk, a.client_id or 'internal', ext)
        storage.get_storage().put(key, data, mime)
        last = a.versions.order_by('-number').first()
        return WorkVersion.objects.create(task=a, kind='reference', number=(last.number if last else 0) + 1, label='Reference', storage_key=key,
                                          original_name=name[:255], mime_type=mime, size=len(data), sha256='', client_visible=True, uploaded_by=actor)


def _register_big(a, actor, kinds, *, kind: str, key: str, name: str, mime: str, size: int, note: str, position=None, total=None, share=False):
    last = a.versions.order_by('-number').first()
    number = (last.number if last else 0) + 1
    label = _label_for(a, kind, position, total)
    v = WorkVersion.objects.create(task=a, kind=kind, number=number, label=label, storage_key=key, original_name=name[:255], mime_type=mime,
                                   size=size, sha256='', note=note[:500], client_visible=_visible_to_client(a, kinds, kind, share), uploaded_by=actor,
                                   draft=a.open_draft if kind == 'edit' else None)
    return v, label


def upload_big(task, actor, upload, *, kind: str = 'edit', note: str = '', send_for_review: bool = False, position=None, total=None,
               share: bool = False) -> WorkVersion:
    """A video or document sent through the CRM itself (used when there is no S3 bucket, and for small files)."""
    name = getattr(upload, 'name', '') or 'file'
    mime, ext = storage.check_big(name, getattr(upload, 'size', 0), direct=False)
    data = upload.read()
    if not storage.looks_right(ext, data[:16]):
        raise storage.WorkFileError(f'{name} does not look like a {ext.upper()} file. Check you chose the right one.')
    with transaction.atomic():
        a = _lock(task)
        kinds = _upload_rights(a, actor, kind)
        key = storage.big_key(a.pk, a.client_id or 'internal', ext)
        storage.get_storage().put(key, data, mime)
        v, label = _register_big(a, actor, kinds, kind=kind, key=key, name=name, mime=mime, size=len(data), note=note, position=position, total=total, share=share)
        ev = _finish_version(a, actor, kinds, v, kind, label, note)
    _after_upload(a, actor, kind, v, ev, note, send_for_review)
    return v


UPLOAD_SALT = 'studio-direct-upload'


def begin_upload(task, actor, *, name: str, size, kind: str = 'edit') -> dict:
    """Step one of a direct upload. Checks the person may add this file and that it is an acceptable type and size, then returns a
    one-time form for the browser to post the file straight to the bucket. With no bucket it says to send the file the usual way."""
    from django.core import signing
    a = WorkTask.objects.select_related('client').get(pk=task.pk)
    _upload_rights(a, actor, kind)
    store = storage.get_storage()
    direct = store.name == 's3'
    mime, ext = storage.check_big(name, size, direct=direct)
    if not direct:
        return {'mode': 'server'}
    key = storage.big_key(a.pk, a.client_id or 'internal', ext)
    post = store.presign_post(key, mime, storage.max_big_bytes(ext))
    token = signing.dumps({'t': a.pk, 'u': actor.pk, 'k': key, 'n': name[:255], 'e': ext, 'kind': kind}, salt=UPLOAD_SALT)
    return {'mode': 's3', 'url': post['url'], 'fields': post['fields'], 'token': token}


def finish_upload(task, actor, token: str, *, note: str = '', send_for_review: bool = False, share: bool = False) -> WorkVersion:
    """Step two. The browser says the file is in the bucket; we check it is really there, the right size and the right kind of file,
    and only then add it to the task. A file that fails is removed from the bucket."""
    from django.core import signing
    try:
        data = signing.loads(token, salt=UPLOAD_SALT, max_age=7200)
    except signing.BadSignature:
        raise WorkError('This upload has expired. Choose the file again.') from None
    if data['t'] != task.pk or data['u'] != actor.pk:
        permissions.denied(actor, MODULE, 'edit', detail='upload token for another task')
    key, name, ext, kind = data['k'], data['n'], data['e'], data['kind']
    existing = WorkVersion.objects.filter(task_id=task.pk, storage_key=key).first()
    if existing is not None:
        return existing                                       # pressed twice: the file is already on the task
    store = storage.get_storage()
    info = store.head(key)
    if info is None:
        raise WorkError('The file did not arrive. Check your connection and try again.')
    problem = ''
    if info['size'] <= 0 or info['size'] > storage.max_big_bytes(ext):
        problem = f'{name} is too large.'
    elif not storage.looks_right(ext, info['start']):
        problem = f'{name} does not look like a {ext.upper()} file. Check you chose the right one.'
    if problem:
        try:
            store.delete(key)
        except Exception:
            logger.exception('Could not remove rejected upload %s', key)
        raise storage.WorkFileError(problem)
    with transaction.atomic():
        a = _lock(task)
        kinds = _upload_rights(a, actor, kind)
        v, label = _register_big(a, actor, kinds, kind=kind, key=key, name=name, mime=storage.BIG_TYPES[ext], size=info['size'], note=note, share=share)
        ev = _finish_version(a, actor, kinds, v, kind, label, note)
    _after_upload(a, actor, kind, v, ev, note, send_for_review)
    return v


# ---------------------------------------------------------------- what the client is shown: watermarked drafts

def proof_text(v) -> str:
    from crm.models import CompanySettings
    name = CompanySettings.get().display_name or 'Preview'
    return f'{name} · Draft {v.draft} · Preview' if v.draft else f'{name} · Preview'


# ---------------------------------------------------------------- time on a task

TIMED_STATES = ('editing', 'revision_in_progress')     # the timer runs by itself while the work is in the hands of the person doing it
MAX_SESSION_MINUTES = 8 * 60                            # a timer left running overnight never counts more than a working day


def _stop(qs, now) -> int:
    n = 0
    for t in qs.select_for_update():
        t.ended_at = now
        t.minutes = max(0, min(int((now - t.started_at).total_seconds() // 60), MAX_SESSION_MINUTES))
        t.save(update_fields=['ended_at', 'minutes'])
        n += 1
    return n


def _start(task, user, now) -> WorkTime:
    """One running timer per person: starting one stops whatever else they had running."""
    running = WorkTime.objects.filter(user=user, source='auto', ended_at__isnull=True)
    same = running.filter(task=task).first()
    if same:
        return same
    _stop(running, now)
    return WorkTime.objects.create(task=task, user=user, started_at=now, source='auto')


def _timers_follow(a, frm, to, now):
    if to in TIMED_STATES and a.assignee_id:
        _start(a, a.assignee, now)
    elif to not in TIMED_STATES:
        _stop(WorkTime.objects.filter(task=a, source='auto', ended_at__isnull=True), now)


def can_time(user, task) -> bool:
    return bool(actor_kinds(user, task) & {'E', 'C'}) and not task.archived_at and task.status not in ('delivered', 'cancelled')


def timer(task, actor, on: bool) -> WorkTime | None:
    """Start or pause your own timer on this task, for work done outside the automatic steps."""
    if 'E' not in actor_kinds(actor, task):
        raise WorkError('Only the person doing the work runs the timer on it.')
    now = timezone.now()
    with transaction.atomic():
        if on:
            if task.archived_at or task.status in ('delivered', 'cancelled', 'on_hold'):
                raise WorkError(f'This {noun(task)} is not open for work.')
            return _start(task, actor, now)
        _stop(WorkTime.objects.filter(task=task, user=actor, source='auto', ended_at__isnull=True), now)
    return None


def add_time(task, actor, minutes, note: str, *, person=None) -> WorkTime:
    """Time worked that the timer did not see. The person doing the work adds their own; a coordinator can add it for them."""
    kinds = actor_kinds(actor, task)
    person = person or actor
    if not kinds & {'E', 'C'} or (person.pk != actor.pk and 'C' not in kinds):
        permissions.denied(actor, MODULE, 'edit', detail=f'time on {task}')
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        raise WorkError('Enter the time in minutes.')
    if not 1 <= minutes <= 12 * 60:
        raise WorkError('Enter between 1 minute and 12 hours.')
    note = (note or '').strip()
    if len(note) < 3:
        raise WorkError('Say what the time was for.')
    now = timezone.now()
    t = WorkTime.objects.create(task=task, user=person, started_at=now - timedelta(minutes=minutes), ended_at=now, minutes=minutes,
                                source='manual', note=note[:300], added_by=actor)
    _event(task.requirement, 'time', actor, f'{name_of(actor)} added {minutes_text(minutes)} for {name_of(person)}: {note}', task=task,
           visibility='internal', field='time', new=minutes, reason=note, bump=False)
    audit.log('work.time', task, actor=actor, changes={'minutes': minutes, 'person': person.pk})
    return t


def minutes_text(m: int) -> str:
    h, mm = divmod(int(m or 0), 60)
    return f'{h}h {mm:02d}m' if h else f'{mm}m'


def _live_minutes(t, now) -> int:
    if t.running:
        return min(int((now - t.started_at).total_seconds() // 60), MAX_SESSION_MINUTES)
    return t.minutes


def time_on(task) -> dict:
    """Time spent on this task: in all, by person, and who has a timer running now."""
    now = timezone.now()
    rows = list(task.times.select_related('user'))
    people = {}
    for t in rows:
        p = people.setdefault(t.user_id, {'user': t.user, 'minutes': 0, 'running': False})
        p['minutes'] += _live_minutes(t, now)
        p['running'] = p['running'] or t.running
    total = sum(p['minutes'] for p in people.values())
    return {'total': total, 'text': minutes_text(total), 'people': sorted(people.values(), key=lambda p: -p['minutes']),
            'rows': rows[:30], 'running_ids': {t.user_id for t in rows if t.running}}


def close_forgotten_timers() -> int:
    """A timer nobody stopped is closed at a working day's length."""
    cutoff = timezone.now() - timedelta(minutes=MAX_SESSION_MINUTES)
    with transaction.atomic():
        return _stop(WorkTime.objects.filter(source='auto', ended_at__isnull=True, started_at__lt=cutoff), timezone.now())


def time_report(user, start, end) -> dict:
    """Minutes worked between two dates, by person and by client, inside what this person may see. Someone without the assign
    permission sees only their own time."""
    from django.db.models import Sum
    qs = WorkTime.objects.filter(task__in=tasks_for(user), started_at__date__gte=start, started_at__date__lt=end)
    if not (permissions.has_perm(user, MODULE, 'assign') or permissions.is_super_admin(user)):
        qs = qs.filter(user=user)
    qs = qs.exclude(source='auto', ended_at__isnull=True)
    by_person = list(qs.values('user', 'user__first_name', 'user__last_name', 'user__username')
                     .annotate(minutes=Sum('minutes'), tasks=Count('task', distinct=True)).order_by('-minutes'))
    by_client = list(qs.values('task__client__display_name').annotate(minutes=Sum('minutes'), tasks=Count('task', distinct=True)).order_by('-minutes'))
    by_task = list(qs.values('task', 'task__number', 'task__title', 'task__client__display_name')
                   .annotate(minutes=Sum('minutes')).order_by('-minutes')[:30])
    for r in by_person + by_client + by_task:
        r['text'] = minutes_text(r['minutes'] or 0)
    return {'people': by_person, 'clients': by_client, 'tasks': by_task, 'total': minutes_text(sum((r['minutes'] or 0) for r in by_person))}


# ---------------------------------------------------------------- comments pinned on a picture

def pins_for(user, version):
    qs = version.pins.select_related('author', 'resolved_by')
    return qs.filter(client_visible=True) if permissions.is_client(user) else qs


def can_pin(user, version) -> bool:
    if not version.is_image or version.task.archived_at or version.task.status == 'cancelled':
        return False
    return version_visible_to(user, version) and (not permissions.is_client(user) or 'K' in actor_kinds(user, version.task))


def add_pin(version, actor, x, y, body: str) -> WorkPin:
    body = (body or '').strip()
    if len(body) < 2:
        raise WorkError('Write what should change at that spot.')
    try:
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        raise WorkError('Click on the picture where the change is needed.')
    if not (0 <= x <= 1 and 0 <= y <= 1):
        raise WorkError('Click on the picture where the change is needed.')
    if not can_pin(actor, version):
        permissions.denied(actor, MODULE, 'view', detail=f'pin on {version.code}')
    client = permissions.is_client(actor)
    with transaction.atomic():
        v = WorkVersion.objects.select_for_update().select_related('task', 'task__requirement').get(pk=version.pk)
        number = (v.pins.order_by('-number').values_list('number', flat=True).first() or 0) + 1
        pin = WorkPin.objects.create(version=v, number=number, x=round(x, 4), y=round(y, 4), body=body[:2000], author=actor, client_visible=client)
        text = f'{name_of(actor)} pinned a comment on {v.code} (point {number}): {body[:300]}'
        ev = _event(v.task.requirement, 'pin', actor, text, task=v.task, visibility='client' if client else 'internal',
                    client_summary=text if client else '', version=v)
    a = v.task
    _tell(([a.assignee] if a.assignee_id else []) + (coordinators_for(a) if client else []), actor,
          f'Comment on {v.code}', body[:200], a, ev, 'work_pin')
    return pin


def resolve_pin(pin, actor) -> WorkPin:
    kinds = actor_kinds(actor, pin.version.task)
    if not (kinds & {'E', 'C'} or pin.author_id == actor.pk):
        permissions.denied(actor, MODULE, 'edit', detail=f'resolve pin {pin.pk}')
    if pin.resolved_at is None:
        pin.resolved_at, pin.resolved_by = timezone.now(), actor
        pin.save(update_fields=['resolved_at', 'resolved_by'])
    return pin


def client_can_download(v) -> bool:
    """A client downloads only what is theirs to keep: a picture they approved, the final files once delivered, and their own files and
    the references shared with them. A draft they have not approved can be looked at, watermarked, never downloaded."""
    if not v.client_visible:
        return False
    if v.kind == 'edit':
        return v.decision == 'approved' or (v.is_final and v.task.status in ('approved', 'scheduled', 'delivered'))
    return True


def can_download(user, v) -> bool:
    if not version_visible_to(user, v):
        return False
    return client_can_download(v) if permissions.is_client(user) else True


def needs_proof(user, v) -> bool:
    """Does this person get the watermarked copy of this file? A client does, for every draft picture they have not approved. Once they
    approve it they see and download the original. The team always sees the original."""
    if not permissions.is_client(user) or v.kind != 'edit' or not v.is_image:
        return False
    return not client_can_download(v)


def can_decide_image(user, v) -> bool:
    """The client approves, or asks for changes on, each picture of the draft in front of them."""
    t = v.task
    if v.kind != 'edit' or not v.client_visible or v.decision or t.status != 'client_review' or t.archived_at:
        return False
    if v.pk not in {f.pk for f in _current_draft_files(t)}:
        return False
    return 'K' in actor_kinds(user, t)


def decide_image(version, actor, decision: str, reason: str = '', suggestion: str = '') -> WorkVersion:
    """One picture approved, or sent back with a reason and suggestions. When every picture of the draft has a decision the task moves
    on by itself: all approved means the draft is approved; any sent back means a revision with every reason listed."""
    reason, suggestion = (reason or '').strip(), (suggestion or '').strip()
    if decision not in ('approved', 'rejected'):
        raise WorkError('Choose approve or ask for changes.')
    if decision == 'rejected' and len(reason) < 3:
        raise WorkError('Say what should change, so the designer knows what to do.')
    with transaction.atomic():
        a = _lock(version.task)
        v = WorkVersion.objects.select_for_update().select_related('task').get(pk=version.pk)
        v.task = a
        if not can_decide_image(actor, v):
            if v.decision:
                raise WorkError(f'{v.code} was already {v.get_decision_display().lower()}.')
            permissions.denied(actor, MODULE, 'edit', detail=f'decide on {v.code}')
        v.decision, v.decision_reason, v.decision_suggestion = decision, reason[:2000], suggestion[:2000]
        v.decided_by, v.decided_at = actor, timezone.now()
        v.save(update_fields=['decision', 'decision_reason', 'decision_suggestion', 'decided_by', 'decided_at'])
        who = name_of(actor)
        if decision == 'rejected':
            points = [f'point {p.number}: {p.body}' for p in v.pins.filter(client_visible=True, resolved_at__isnull=True)]
            if points:
                v.decision_suggestion = (suggestion + ('\n' if suggestion else '') + 'On the picture: ' + '; '.join(points))[:2000]
                v.save(update_fields=['decision_suggestion'])
                suggestion = v.decision_suggestion
        if decision == 'approved':
            text = f'{who} approved {v.code}.'
        else:
            text = f'{who} asked for changes on {v.code}: {reason}' + (f' Suggestion: {suggestion}' if suggestion else '')
        ev = _event(a.requirement, 'image_decision', actor, text, task=a, visibility='client', client_summary=text, version=v,
                    field='decision', new=decision, reason=reason)
        audit.log('work.image_decision', a, actor=actor, changes={'version': v.number, 'decision': decision})
        files = _current_draft_files(a)
        pending = [f for f in files if not f.decision]
    _tell(coordinators_for(a) + ([a.assignee] if a.assignee_id else []), actor,
          f'{a.client_name} approved {v.code}' if decision == 'approved' else f'{a.client_name} asked for changes on {v.code}',
          reason[:200] if decision == 'rejected' else '', a, ev, 'work_image_decision', level='info' if decision == 'approved' else 'warning')
    if not pending:
        rejected = [f for f in files if f.decision == 'rejected']
        if rejected:
            lines = [f'{f.code}: {f.decision_reason}' + (f' Suggestion: {f.decision_suggestion}' if f.decision_suggestion else '') for f in rejected]
            transition(a, 'revision_requested', actor, reason='\n'.join(lines))
        else:
            transition(a, 'approved', actor, reason='Every picture of the draft was approved.')
    return v


def share_path(v) -> str:
    """The private link that shows this picture to anyone who has it: watermarked, without signing in. Made the first time it is asked for."""
    import secrets
    if not v.share_token:
        token = secrets.token_urlsafe(18)
        WorkVersion.objects.filter(pk=v.pk, share_token__isnull=True).update(share_token=token)
        v.share_token = WorkVersion.objects.values_list('share_token', flat=True).get(pk=v.pk)
    return reverse('crm:studio_public_image', args=[v.share_token])


def by_share_token(token: str):
    if not token or len(token) > 40:
        return None
    v = WorkVersion.objects.select_related('task', 'task__client').filter(share_token=token).first()
    if v is None or v.task.archived_at or v.task.status == 'cancelled' or not v.is_image:
        return None
    return v


def ensure_proof(v) -> str:
    """The watermarked copy of a draft picture, made the first time it is needed and kept."""
    if v.proof_key:
        return v.proof_key
    store = storage.get_storage()
    data = store.read(v.preview_key or v.storage_key)
    key = storage.new_key(v.task_id, v.task.client_id or 'internal', v.number, 'jpg', proof=True)
    store.put(key, storage.make_proof(data, proof_text(v)), 'image/jpeg')
    WorkVersion.objects.filter(pk=v.pk).update(proof_key=key)
    v.proof_key = key
    return key


def replace_original(task, actor, upload, *, reason: str) -> WorkVersion:
    """The client sent the wrong picture, or a duplicate. The old file stays in the history; the new one becomes the original."""
    reason = (reason or '').strip()
    if len(reason) < 3:
        raise WorkError('Say why the photo is being replaced.')
    processed = storage.process(upload)
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'C', 'replace')
        if a.category != 'photo_edit':
            raise WorkError('Only a photo can be replaced. Add a new file instead.')
        if a.status in ('approved', 'delivered', 'cancelled'):
            raise WorkError('A photo that is already finished cannot be replaced. Add it as a new photo instead.')
        previous = a.original()
        v = _store(task=a, processed=processed, kind='original', label='Original (replaced)', actor=actor, client_visible=True, note=reason)
        if previous is not None:
            WorkVersion.objects.filter(pk=previous.pk).update(superseded_at=timezone.now())
        ev = _event(a.requirement, 'replaced', actor, f'{name_of(actor)} replaced the original photo. Reason: {reason}', task=a, visibility='client',
                    client_summary=f'The original photo was replaced. {reason}', version=v, field='original',
                    old=previous.original_name if previous else '', new=a.title, reason=reason)
        audit.log('work.replaced', a, actor=actor, changes={'reason': reason, 'version': v.number})
    _tell(([a.assignee] if a.assignee_id else []) + list(client_users(a.client)), actor, f'The photo for {a.number} was replaced', reason, a, ev, 'work_replaced')
    return v


def add_task(requirement, actor, upload) -> WorkTask:
    """Add a photo to a batch that was already sent (for example one the client sent over WhatsApp)."""
    processed = storage.process(upload)
    with transaction.atomic():
        requirement = Requirement.objects.select_for_update(of=('self',)).select_related('client', 'client__owner').get(pk=requirement.pk)
        if requirement.submitted_at is None:
            raise WorkError('This batch has not been sent yet.')
        if requirement.category != 'photo_edit':
            raise WorkError('Photos can only be added to a photo submission. Open the request and add a file there.')
        if not permissions.has_perm(actor, MODULE, 'approve') or permissions.is_client(actor):
            permissions.denied(actor, MODULE, 'approve', detail=f'add image to {requirement}')
        if not requirements_for(actor).filter(pk=requirement.pk).exists():
            permissions.denied(actor, MODULE, 'approve', detail=f'add image to {requirement}')
        if requirement.tasks.count() >= MAX_FILES_PER_REQUIREMENT:
            raise WorkError(f'One submission can hold {MAX_FILES_PER_REQUIREMENT} photos.')
        now = timezone.now()
        task = WorkTask.objects.create(requirement=requirement, client=requirement.client, category=requirement.category,
                                          title=(getattr(upload, 'name', '') or 'photo')[:255],
                                          number=numbering.allocate_task_id(), created_by=actor,
                                          coordinator=requirement.client.owner if requirement.client.owner.is_active else None,
                                          instructions=requirement.note, status_changed_at=now, last_activity_at=now)
        v = _store(task, processed, kind='original', label='Original', actor=actor, client_visible=True)
        _event(requirement, 'task_added', actor, f'{name_of(actor)} added {task.title} ({task.number}) to {requirement.number}.', task=task,
               visibility='client', client_summary='A photo was added to your submission.', version=v)
        audit.log('work.added', task, actor=actor, changes={'requirement': requirement.number})
        from . import packages
        packages.check_new([task])
    return task


def archive(task, actor, reason: str) -> WorkTask:
    """Remove a photo from the working lists without deleting anything. Its files and timeline stay."""
    reason = (reason or '').strip()
    if len(reason) < 3:
        raise WorkError(f'Say why this {noun(task)} is being removed.')
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'C', 'remove')
        if a.archived_at:
            return a
        if a.status == 'delivered':
            raise WorkError(f'A delivered {noun(a)} is part of the client record and cannot be removed.')
        a.archived_at, a.archived_by, a.archive_reason = timezone.now(), actor, reason[:300]
        a.save(update_fields=['archived_at', 'archived_by', 'archive_reason', 'updated_at'])
        ev = _event(a.requirement, 'archived', actor, f'{name_of(actor)} removed the {noun(a)}. Reason: {reason}', task=a, visibility='client',
                    client_summary=f'The {noun(a)} was removed from your list. {reason}', reason=reason)
        audit.log('work.archived', a, actor=actor, changes={'reason': reason})
    _tell(([a.assignee] if a.assignee_id else []), actor, f'{a.number} was removed', reason, a, ev, 'work_archived')
    return a


def restore(task, actor, reason: str = '') -> WorkTask:
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'C', 'restore')
        if not a.archived_at:
            return a
        a.archived_at, a.archived_by, a.archive_reason = None, None, ''
        a.save(update_fields=['archived_at', 'archived_by', 'archive_reason', 'updated_at'])
        _event(a.requirement, 'restored', actor, f'{name_of(actor)} restored the {noun(a)}.', task=a, visibility='client',
               client_summary=f'The {noun(a)} is back on your list.', reason=reason)
        audit.log('work.restored', a, actor=actor, changes={})
    return a


# ---------------------------------------------------------------- the client's two decisions

def approve(task, actor, reason: str = '') -> WorkTask:
    return transition(task, 'approved', actor, reason=reason)


def request_revision(task, actor, what: str) -> WorkTask:
    what = (what or '').strip()
    if len(what) < 5:
        raise WorkError('Tell us what to change, in a few words.')
    return transition(task, 'revision_requested', actor, reason=what)


# ---------------------------------------------------------------- reading it back

def progress(requirement) -> dict:
    """The overall state of a batch, worked out from its photos. It is never stored, so it can never disagree with them."""
    counts = {s: 0 for s in STATUS_LABELS}
    rows = requirement.tasks.filter(archived_at__isnull=True).values('status').annotate(n=Count('id'))
    total = 0
    for r in rows:
        counts[r['status']] = r['n']
        total += r['n']
    finished = counts['approved'] + counts['scheduled'] + counts['delivered']
    cancelled = counts['cancelled']
    live = total - cancelled
    return {'total': total, 'done': finished, 'cancelled': cancelled, 'counts': {k: v for k, v in counts.items() if v},
            'percent': round(100 * finished / live) if live else 0,
            'waiting_client': counts['client_review'], 'editing': sum(counts[s] for s in ('assigned', 'editing', 'revision_in_progress', 'changes_internal')),
            'new': counts['new'] + counts['coordinator_review'] + counts['ready'] + counts['clarification'], 'revision': counts['revision_requested'],
            'review': counts['internal_review'] + counts['supervisor_review']}


def counts_for(user) -> dict:
    qs = tasks_for(user).filter(archived_at__isnull=True)
    today = india.today()
    by = {r['status']: r['n'] for r in qs.values('status').annotate(n=Count('id'))}
    c = {
        'total': sum(by.values()), 'new': by.get('new', 0), 'coordinator_review': by.get('coordinator_review', 0), 'clarification': by.get('clarification', 0), 'ready': by.get('ready', 0),
        'assigned': by.get('assigned', 0), 'editing': by.get('editing', 0) + by.get('revision_in_progress', 0) + by.get('changes_internal', 0),
        'internal_review': by.get('internal_review', 0), 'supervisor_review': by.get('supervisor_review', 0), 'client_review': by.get('client_review', 0),
        'revision': by.get('revision_requested', 0), 'approved': by.get('approved', 0), 'delivered': by.get('delivered', 0),
        'on_hold': by.get('on_hold', 0), 'overdue': qs.filter(status__in=ACTIVE, deadline__lt=today).count(),
        'unassigned': qs.filter(status='new', assignee__isnull=True).count(),
        'submissions': requirements_for(user).count(),
        'ready_to_deliver': qs.filter(ready_to_deliver_q()).count(), 'needs_production': qs.filter(needs_production_q()).count(),
    }
    c['being_edited'] = c['assigned'] + c['editing']
    c['finished'] = c['approved'] + c['delivered']
    return c


def workload(user) -> list[dict]:
    """Per person: what they hold, what is late. For coordinators and HR. People are only the ones whose photos this user may see."""
    qs = tasks_for(user).filter(archived_at__isnull=True)
    today = india.today()
    rows = []
    for field, label in (('assignee', 'Specialist'), ('coordinator', 'Coordinator')):
        grouped = (qs.exclude(**{f'{field}__isnull': True}).values(field, f'{field}__first_name', f'{field}__username')
                   .annotate(total=Count('id'), active=Count('id', filter=Q(status__in=ACTIVE)),
                             working=Count('id', filter=Q(status__in=WORKING)),
                             late=Count('id', filter=Q(status__in=ACTIVE, deadline__lt=today)),
                             waiting=Count('id', filter=Q(status='client_review')),
                             done=Count('id', filter=Q(status__in=('approved', 'delivered'))),
                             revisions=Count('id', filter=Q(revision_count__gt=0))))
        for r in grouped:
            rows.append({'role': label, 'user_id': r[field], 'name': r[f'{field}__first_name'] or r[f'{field}__username'], **{k: r[k] for k in ('total', 'active', 'working', 'late', 'waiting', 'done', 'revisions')}})
    rows.sort(key=lambda r: (r['role'], -r['late'], -r['active']))
    return rows


# ---------------------------------------------------------------- client logins

def create_client_login(client, actor, *, username: str, full_name: str = '', email: str = '') -> tuple:
    """A login for someone at the client's company. The same sign-in page as staff; what they can see follows from the link
    to the client and the Client role. Returns (user, temporary password); the password is shown once and must be changed."""
    import secrets
    from crm.models import Role, UserProfile
    if not permissions.has_perm(actor, MODULE, 'configure'):
        permissions.denied(actor, MODULE, 'configure', detail='create client login')
    username = (username or '').strip()
    if len(username) < 3:
        raise WorkError('Choose a username of at least 3 characters.')
    User = get_user_model()
    if User.objects.filter(username__iexact=username).exists():
        raise WorkError('That username is already taken. Choose another.')
    if email and User.objects.filter(email__iexact=email).exists():
        raise WorkError('That email already belongs to another login.')
    role = Role.objects.filter(code='image_client').first()
    if role is None:
        raise WorkError('The Client role is missing. Ask an administrator to run the database update.')
    password = secrets.token_urlsafe(12)
    first, _, last = (full_name or '').strip().partition(' ')
    with transaction.atomic():
        user = User.objects.create_user(username=username, email=email.strip(), password=password, first_name=first[:150], last_name=last[:150])
        ClientAccess.objects.create(user=user, client=client, created_by=actor)
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.roles.set([role])
        profile.must_change_password = True
        profile.save(update_fields=['must_change_password'])
        audit.log('work.client_login_created', client, actor=actor, changes={'username': username})
    return user, password


def reset_client_password(access, actor) -> str:
    import secrets
    if not permissions.has_perm(actor, MODULE, 'configure'):
        permissions.denied(actor, MODULE, 'configure', detail='reset client password')
    password = secrets.token_urlsafe(12)
    with transaction.atomic():
        access.user.set_password(password)
        access.user.save(update_fields=['password'])
        profile = access.user.crm_profile
        profile.must_change_password = True
        profile.failed_logins, profile.locked_until = 0, None
        profile.save(update_fields=['must_change_password', 'failed_logins', 'locked_until'])
        audit.log('work.client_password_reset', access.client, actor=actor, changes={'username': access.user.get_username()})
    from crm.modules.auth.views import end_sessions
    end_sessions(access.user)
    return password


def set_client_login_active(access, actor, active: bool) -> None:
    if not permissions.has_perm(actor, MODULE, 'configure'):
        permissions.denied(actor, MODULE, 'configure', detail='change client login')
    access.user.is_active = active
    access.user.save(update_fields=['is_active'])
    audit.log('work.client_login_active' if active else 'work.client_login_stopped', access.client, actor=actor,
              changes={'username': access.user.get_username()})
    if not active:
        from crm.modules.auth.views import end_sessions
        end_sessions(access.user)


# ================================================================ Phase 2: structured requests

def _clean_links(links) -> list[str]:
    out = []
    for raw in links or []:
        link = (raw or '').strip()
        if not link:
            continue
        if not briefs.valid_url(link):
            raise WorkError(f'"{link[:60]}" is not a web address. Start it with http:// or https://.')
        out.append(link[:500])
    return out[:10]


def client_of_user(user):
    access = ClientAccess.objects.select_related('client').filter(user=user).first()
    return access.client if access else None


def create_requirement(*, client, actor, category: str, title: str, description: str = '', platforms=None, preferred_deadline=None,
                       priority: str = 'normal', links=None, brief=None, photos=None, voice=None, source: str = 'portal',
                       requested_by: str = '', coordinator=None, coordinator_note: str = '', supervisor_note: str = '',
                       deliverable=None, skip_brief: bool = False, system: bool = False, needs_approval: bool = False,
                       meeting_at=None, meeting_place: str = '', assignee=None, ask_ok: bool = False, quick: bool = False) -> Requirement:
    """A task of any kind. A client raises one for their own company (their photo editing goes through the upload page). Staff raise
    one for a client, saying where it came from and who asked, or with no client at all for the team's own work. One task is created,
    given to `assignee` straight away when one is named, and the right people are told. All of it happens or none of it.
    `ask_ok` holds the work until a supervisor approves the task itself. `quick` is the team's own form: for staff, the title is enough."""
    with transaction.atomic():
        requirement = _create_requirement(client=client, actor=actor, category=category, title=title, description=description, platforms=platforms,
                                          preferred_deadline=preferred_deadline, priority=priority, links=links, brief=brief, photos=photos, voice=voice,
                                          source=source, requested_by=requested_by, coordinator=coordinator, coordinator_note=coordinator_note,
                                          supervisor_note=supervisor_note, deliverable=deliverable, skip_brief=skip_brief, system=system,
                                          needs_approval=needs_approval, meeting_at=meeting_at, meeting_place=meeting_place, ask_ok=ask_ok, quick=quick)
        if assignee is not None:
            assign(requirement.tasks.get(), assignee, actor)
    return requirement


def _create_requirement(*, client, actor, category, title, description, platforms, preferred_deadline, priority, links, brief, photos, voice,
                        source, requested_by, coordinator, coordinator_note, supervisor_note, deliverable, skip_brief, system, needs_approval,
                        meeting_at, meeting_place, ask_ok, quick) -> Requirement:
    import secrets
    is_client = permissions.is_client(actor)
    if category not in CATEGORY_LABELS or (category == 'photo_edit' and is_client):
        raise WorkError('Choose what kind of work you need.')
    if is_client:
        client = client_of_user(actor)                      # a client can only ever raise a request for their own company
        if client is None:
            permissions.denied(actor, MODULE, 'create', detail='no company linked to this login')
        if category == 'meeting':
            raise WorkError('Choose what kind of work you need.')
        source, requested_by, coordinator, coordinator_note, supervisor_note = 'portal', '', None, '', ''
    if client is None:                                      # the team's own task
        if system or not permissions.has_perm(actor, MODULE, 'create'):
            permissions.denied(actor, MODULE, 'create', detail='internal task')
    elif not system and not can_upload_for(actor, client):        # `system` is the monthly job making promised work, never a person's request
        permissions.denied(actor, MODULE, 'create', detail=f'request for client {getattr(client, "pk", None)}')
    is_meeting = category == 'meeting'
    client_step = client is not None and not is_meeting
    meeting_place = (meeting_place or '').strip()[:300] if is_meeting else ''
    if not is_meeting:
        meeting_at = None
    elif meeting_at is None:
        raise WorkError('Choose the date and time of the meeting.')
    elif timezone.localtime(meeting_at).date() < india.today():
        raise WorkError('Choose a day that is today or later.')
    can_direct = permissions.is_super_admin(actor) or permissions.has_perm(actor, MODULE, 'override')
    if supervisor_note.strip() and not can_direct:
        permissions.denied(actor, MODULE, 'override', detail='supervisor instruction on a new request')
    if coordinator is not None and not can_direct:
        coordinator = None                                   # only a supervisor or administrator hands a request to another coordinator
    if source not in SOURCE_LABELS:
        raise WorkError('Choose where the request came from.')
    title = (title or '').strip()
    if not title:
        raise WorkError('Give the request a short title.')
    description = (description or '').strip()
    if len(description) < storage.MIN_NOTE and voice is None and not is_meeting and not (quick and not is_client):
        raise WorkError(f'Tell us what you need: write at least {storage.MIN_NOTE} characters, or record a voice message.')
    if priority not in dict(PRIORITIES):
        raise WorkError('Choose a priority.')
    clean, errors = ([], {}) if skip_brief or not client_step else briefs.validate(category, briefs.answers_from_dict(category, brief or {}))
    if errors:
        raise WorkError(' '.join(errors.values()))
    links = _clean_links(links)
    if isinstance(platforms, str):
        platforms = [p.strip() for p in platforms.split(',')]
    platform_text = ', '.join(p.strip() for p in (platforms or []) if p and p.strip())[:200]
    files = list(photos or [])
    if len(files) > MAX_FILES_PER_REQUIREMENT:
        raise WorkError(f'Add at most {MAX_FILES_PER_REQUIREMENT} files.')
    processed = [storage.process(f) for f in files if not storage.is_big(getattr(f, 'name', ''))]
    documents = []                                   # videos and documents: checked now, stored with the request
    for f in files:
        name = getattr(f, 'name', '')
        if not storage.is_big(name):
            continue
        mime, ext = storage.check_big(name, getattr(f, 'size', 0), direct=False)
        data = f.read()
        if not storage.looks_right(ext, data[:16]):
            raise storage.WorkFileError(f'{name} does not look like a {ext.upper()} file.')
        documents.append((name, mime, ext, data))
    on_behalf = not is_client and client is not None
    if client is None:
        source, requested_by = 'other', ''
    deadline = deliverable.due_date if deliverable is not None else None
    if is_meeting:
        deadline = timezone.localtime(meeting_at).date()
    elif client is None or (quick and not is_client):
        deadline = preferred_deadline                      # the date typed by the person giving the task is the date it is due
    with transaction.atomic():
        owner = (client.owner if client.owner.is_active else None) if client is not None else actor
        coord = coordinator if (coordinator is not None and coordinator.is_active and not permissions.is_client(coordinator)) else owner
        now = timezone.now()
        requirement = Requirement.objects.create(
            client=client, submitted_by=actor, created_by=actor, category=category, on_behalf=on_behalf, source=source,
            requested_by_name=(requested_by or '').strip()[:150] if on_behalf else '', title=title[:200], platforms=platform_text,
            preferred_deadline=preferred_deadline, priority=priority, reference_links=links, brief=clean, coordinator=coord,
            batch_token=secrets.token_hex(16), note=description[:4000], submitted_at=now,
            number=numbering.allocate_simple(REQUIREMENT_SERIES))
        task = WorkTask.objects.create(
            requirement=requirement, client=client, category=category, title=title[:255], number=numbering.allocate_task_id(),
            created_by=actor, coordinator=coord, instructions=description[:4000], priority=priority,
            client_deadline=preferred_deadline if client_step else None,
            supervisor=actor if supervisor_note.strip() else None, status_changed_at=now, last_activity_at=now,
            deliverable=deliverable, deadline=deadline, needs_approval=bool(needs_approval), meeting_at=meeting_at, meeting_place=meeting_place,
            awaiting_ok=bool(ask_ok) and not is_client and not system)
        if not is_client and not tasks_for(actor).filter(pk=task.pk).exists():
            # a manager raising work for a client outside their team looks after it themselves, or they could not open what they made
            task.coordinator = requirement.coordinator = actor
            task.save(update_fields=['coordinator'])
            requirement.save(update_fields=['coordinator'])
        if deliverable is None and client is not None and not is_meeting:
            _count_against_plan(task)
        for p in processed:
            _store(task, p, kind='reference', label='Reference', actor=actor, client_visible=True)
        for name, mime, ext, data in documents:
            key = storage.big_key(task.pk, client.pk if client is not None else 'internal', ext)
            storage.get_storage().put(key, data, mime)
            last = task.versions.order_by('-number').first()
            WorkVersion.objects.create(task=task, kind='reference', number=(last.number if last else 0) + 1, label='Reference', storage_key=key,
                                       original_name=name[:255], mime_type=mime, size=len(data), sha256='', client_visible=True, uploaded_by=actor)
        if voice is not None:
            _store_voice(client, requirement, None, actor, voice, 'client')
        who = name_of(actor)
        how = ''
        if on_behalf:
            how = f' ({SOURCE_LABELS[source]}' + (f', asked by {requested_by.strip()}' if requested_by.strip() else '') + ')'
        if system:
            line = f'Planned monthly work: {title} ({CATEGORY_LABELS[category]}, {requirement.number}).'
        elif not client_step:
            line = f'{who} created the {task.noun}: {title} ({requirement.number}).'
        else:
            line = f'{who} {"entered a request for the client" if on_behalf else "sent a request"}{how}: {title} ({CATEGORY_LABELS[category]}, {requirement.number}).'
        ev = _event(requirement, 'submitted', None if system else actor, line,
                    task=task, visibility='client' if client_step else 'internal',
                    client_summary='' if not client_step else (f'Planned work: "{title}".' if deliverable is not None else f'Your request "{title}" was received.'))
        audit.log('work.submitted', requirement, actor=actor, changes={'number': requirement.number, 'category': category, 'client': str(client or ''),
                                                                        'source': source, 'on_behalf': on_behalf})
    if coordinator_note.strip():
        add_note(task, actor, 'coordinator', coordinator_note)
    if supervisor_note.strip():
        add_note(task, actor, 'supervisor', supervisor_note)
    task = WorkTask.objects.select_related('client', 'client__owner', 'coordinator').get(pk=task.pk)
    link = url_for(task)
    teller = None if system else actor
    if client is None:
        headline = f'New {task.noun} from {who}'
        body = f'{title}. {CATEGORY_LABELS[category]}, internal.'
    else:
        headline = f'New request from {client.display_name}' if client_step else f'New meeting with {client.display_name}'
        body = f'{title}. {CATEGORY_LABELS[category]} for {client.display_name}, from {"the monthly plan" if system else who}.'
    _tell(coordinators_for(task), teller, headline, body, task, ev, 'work_requirement', url=link)
    known = {c.pk for c in coordinators_for(task)}
    if task.awaiting_ok:
        approvers = supervisors_for(task)
        _tell(approvers, actor, f'{task.number} needs your approval', f'{title}. Created by {who}.', task, ev, 'work_creation', level='warning', url=link)
        known |= {u.pk for u in approvers}
    extra = list(users_with_role(HR_ROLE)) if client_step else []
    extra += list(users_with_role('studio_supervisor')) + list(notify.owners())
    if deliverable is None:                         # planned monthly work is not news to the owners or the client
        _tell([u for u in extra if u.pk not in known], actor, headline, body, task, ev, 'work_requirement_admin', url=link)
        _tell(clients_of(task), actor, 'We received your request', f'"{title}" ({requirement.number}). We will keep you updated.', task, ev, 'work_received', url=link)
    if client_step:
        from . import packages
        packages.check_new([task])
    return requirement


# ---------------------------------------------------------------- notes: who says what, kept apart

def can_write_note(user, task, kind: str) -> bool:
    if user is None or not user.is_authenticated or permissions.is_client(user) or kind not in NOTE_LABELS:
        return False
    kinds = actor_kinds(user, task)
    if kind == 'coordinator':
        return 'C' in kinds
    if kind == 'supervisor':
        return 'S' in kinds
    return 'E' in kinds or permissions.is_super_admin(user)


def writable_note_kinds(user, task) -> list[tuple[str, str]]:
    return [(k, label) for k, label in NOTE_LABELS.items() if can_write_note(user, task, k)]


def notes_for(user, task, *, current_only: bool = False):
    """The notes this person may read: the team reads all of them, a client only the coordinator notes that were shared."""
    qs = WorkNote.objects.filter(task=task).select_related('author', 'replaces').prefetch_related('acks__user')
    if permissions.is_client(user):
        if not is_client_of(user, task):
            return qs.none()
        qs = qs.filter(kind='coordinator', shared=True)
    elif not tasks_for(user).filter(pk=task.pk).exists():
        return qs.none()
    if current_only:
        qs = qs.filter(replaced_by__isnull=True)
    return qs


def add_note(task, actor, kind: str, body: str, *, share: bool = False, replaces=None) -> WorkNote:
    """Write a note. A note is never edited: changing one adds a new note that replaces it and the old one stays on record."""
    if kind not in NOTE_LABELS:
        raise WorkError('Choose what kind of note this is.')
    body = (body or '').strip()
    with transaction.atomic():
        a = _lock(task)
        if not can_write_note(actor, a, kind):
            permissions.denied(actor, MODULE, 'edit', detail=f'{kind} note on {a}')
        if not body:
            raise WorkError('Write the note first.')
        shared = bool(share) and kind == 'coordinator' and a.has_client_step      # only a coordinator note can ever reach the client
        if replaces is not None and (replaces.task_id != a.pk or replaces.kind != kind):
            raise WorkError('That note belongs somewhere else.')
        note = WorkNote.objects.create(task=a, kind=kind, body=body[:4000], shared=shared, author=actor, author_name=name_of(actor),
                                       author_role=role_of(actor), replaces=replaces)
        if kind == 'supervisor' and a.supervisor_id is None:
            WorkTask.objects.filter(pk=a.pk).update(supervisor=actor)
            a.supervisor = actor
        label = NOTE_LABELS[kind]
        verb = 'updated the' if replaces else 'added a'
        ev = _event(a.requirement, 'note', actor, f'{name_of(actor)} {verb} {label.lower()}: {body[:200]}', task=a,
                    visibility='client' if shared else 'internal', client_summary=f'A note for you: {body[:200]}' if shared else '',
                    field=kind, new=body[:2000])
        audit.log('work.note', a, actor=actor, changes={'kind': kind, 'shared': shared, 'replaces': replaces.pk if replaces else None})
    team = [a.assignee] if a.assignee_id else []
    coords = coordinators_for(a)
    sup = [a.supervisor] if a.supervisor_id else []
    if kind == 'supervisor':
        _tell(team + coords, actor, f'Instruction from the supervisor on {a.number}', body[:200], a, ev, 'work_instruction', level='warning')
    elif kind == 'coordinator':
        _tell(team + sup, actor, f'Coordinator note on {a.number}', body[:200], a, ev, 'work_note')
        if shared:
            _tell(client_users(a.client), actor, f'A message about {a.number}', body[:200], a, ev, 'work_comment_client')
    else:
        _tell(coords + sup, actor, f'Production note on {a.number}', body[:200], a, ev, 'work_note')
    return note


def acknowledge(note, user, response: str = '') -> WorkNoteAck:
    """The person on the task confirms they have read an instruction, with an answer if they like. Once each."""
    task = note.task
    kinds = actor_kinds(user, task)
    if permissions.is_client(user) or not (kinds & set('CES')):
        permissions.denied(user, MODULE, 'view', detail=f'acknowledge note {note.pk}')
    response = (response or '').strip()[:300]
    with transaction.atomic():
        ack, created = WorkNoteAck.objects.get_or_create(note=note, user=user, defaults={'response': response})
        if created:
            ev = _event(task.requirement, 'ack', user, f'{name_of(user)} acknowledged the {NOTE_LABELS[note.kind].lower()}' + (f': {response}' if response else '.'),
                        task=task, visibility='internal', new=response)
            audit.log('work.ack', task, actor=user, changes={'note': note.pk})
    if created:
        _tell([note.author] if note.author_id else [], user, f'{name_of(user)} acknowledged your instruction on {task.number}', response, task, ev, 'work_ack')
    return ack


def pending_acks(user):
    """Supervisor instructions given to this person's tasks that they have not yet acknowledged and that are still current."""
    return (WorkNote.objects.filter(kind='supervisor', task__assignee=user, replaced_by__isnull=True, task__archived_at__isnull=True)
            .exclude(task__status__in=('delivered', 'cancelled')).exclude(acks__user=user).exclude(author=user))


def set_supervisor(task, user, actor, reason: str = '') -> WorkTask:
    with transaction.atomic():
        a = _lock(task)
        _need(actor, a, 'S', 'supervisor')
        if user is not None and (not user.is_active or permissions.is_client(user)):
            raise WorkError('Choose someone from the team.')
        old = a.supervisor
        if old and user and old.pk == user.pk:
            return a
        a.supervisor = user
        a.save(update_fields=['supervisor', 'updated_at'])
        ev = _changed(a, actor, 'supervisor', 'supervisor', 'the supervisor', name_of(old) if old else '', name_of(user) if user else '', reason)
    _tell([user] if user else [], actor, f'You are now supervising {a.number}', a.client_name, a, ev, 'work_coordinator')
    return a


# ---------------------------------------------------------------- the supervisor steps in

NEEDS_ASSIGNEE = {'assigned', 'editing', 'changes_internal', 'revision_in_progress', 'internal_review', 'supervisor_review', 'client_review'}
NEEDS_EDIT = {'internal_review', 'supervisor_review', 'client_review'}
CLIENT_ONLY_STAGES = {'clarification', 'client_review', 'revision_requested', 'revision_in_progress', 'scheduled', 'delivered'}


def intervene(task, to: str, actor, *, reason: str) -> WorkTask:
    """Move a task to any stage, whatever the normal order says. Only a supervisor or an administrator may, they must say why, and
    the work itself is still protected: nothing can be sent to review or the client before something was made, and a delivered task
    can only be reopened by an administrator. The move is recorded as an intervention, never as an ordinary step."""
    reason = (reason or '').strip()
    with transaction.atomic():
        a = _lock(task)
        if 'S' not in actor_kinds(actor, a):
            permissions.denied(actor, MODULE, 'override', detail=f'step in on {a}')
        if to not in STATUS_LABELS or to in RETIRED_STATUSES:
            raise WorkError('Choose a stage.')
        if len(reason) < 5:
            raise WorkError('Say why you are stepping in, in a few words, so everyone can see.')
        frm = a.status
        if a.archived_at:
            raise WorkError(f'This {noun(a)} was removed. Restore it first.')
        if to == frm:
            raise WorkError('It is already at that stage.')
        if frm == 'delivered' and not permissions.is_super_admin(actor):
            raise WorkError('A delivered task is closed. Only an administrator can reopen it.')
        if to in CLIENT_ONLY_STAGES and not a.has_client_step:
            raise WorkError(f'This {noun(a)} does not go to a client, so it has no "{STATUS_LABELS[to]}" stage.')
        if to in NEEDS_ASSIGNEE and not a.assignee_id:
            raise WorkError('Give it to someone first.')
        edit = a.latest_edit()
        if to in NEEDS_EDIT and edit is None and a.has_client_step:
            raise WorkError('Nothing has been made yet, so there is nothing to send for review.')
        now = timezone.now()
        if to in NEEDS_EDIT:
            _seal_draft(a)
        if to == 'client_review':
            edit = _share_draft(a, now)
            a.client_wait_since = now
        elif frm == 'client_review':
            a.client_wait_since = None
        if to == 'on_hold':
            a.resume_status = frm
        elif frm == 'on_hold':
            a.resume_status = ''
        if a.awaiting_ok and to != 'cancelled':
            _clear_ok(a, actor)                                 # a supervisor moving it on has accepted it
        if a.supervisor_id is None:
            a.supervisor = actor
        a.status, a.status_changed_at = to, now
        a.save(update_fields=['status', 'status_changed_at', 'resume_status', 'client_wait_since', 'supervisor', 'drafts_sent', 'updated_at'])
        client_visible = to in CLIENT_SEES and a.has_client_step
        ev = _event(a.requirement, 'intervention', actor,
                    f'{name_of(actor)} stepped in and moved it from "{a.stage(frm)}" to "{a.stage(to)}". Reason: {reason}',
                    task=a, visibility='client' if client_visible else 'internal',
                    client_summary=CLIENT_SEES.get(to, '') if client_visible else '', field='status', old=frm, new=to, reason=reason,
                    version=edit if to == 'client_review' else None)
        audit.log('work.intervened', a, actor=actor, changes={'from': frm, 'to': to, 'reason': reason})
    _notify_status(a, to, actor, ev, reason)
    _tell(coordinators_for(a) + ([a.assignee] if a.assignee_id else []), actor, f'The supervisor stepped in on {a.number}',
          f'Now "{a.stage(to)}". {reason}', a, ev, 'work_instruction', level='warning')
    return a
