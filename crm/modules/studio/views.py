"""Client work: the client's own pages and the team's pages, on the one set of URLs. What a person sees and may do comes from
their permissions and their link to a client, never from a separate app."""
from __future__ import annotations

import logging
from datetime import date, timedelta

from django.contrib import messages
from django.db.models import Q
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from crm.core import audit, india, permissions
from crm.core.views import Filter, ListPage, get_scoped, staff_required
from crm.models import (OperationalException, QaItem, WorkApproval, BriefField, Client, ClientAccess, WorkNote, WorkPackage, WorkTask, Requirement, WorkVersion, WorkVoice)
from crm.models.operations import WORK_EXCEPTIONS
from crm.models.work import ACTIVE, CATEGORIES, ENGINEERING, CLIENT_CATEGORIES, CLIENT_LABELS, FIELD_KINDS, PRIORITIES, SOURCES, STATUSES, TEST_RESULTS, VERSION_KINDS

from . import ads, briefs, monthly, packages, release
from . import services as svc
from . import storage

MODULE = 'studio'
logger = logging.getLogger('crm.work')

# Old addresses (/crm/images/...) still work. Only the words for a requirement changed in the path.
LEGACY_SEGMENTS = {'submissions': 'requirements'}


def legacy_redirect(request, rest=''):
    """The module used to live at /crm/images/. Shared links, saved notifications and installed apps still point there, so
    every old address is sent to its new one. 307 keeps the method, so a form that was open during the move still posts."""
    parts = rest.split('/') if rest else ['']
    parts[0] = LEGACY_SEGMENTS.get(parts[0], parts[0])
    target = '/crm/studio/' + '/'.join(parts)
    query = request.META.get('QUERY_STRING', '')
    resp = HttpResponseRedirect(target + (('?' + query) if query else ''))
    resp.status_code = 307
    return resp


def _gone(request, what='This item'):
    """Something that does not exist, was removed, or belongs to someone else. Never a blank page or a hint which it was."""
    return render(request, 'crm/studio/gone.html', {'what': what}, status=404)


def _asset(request, pk):
    return (svc.tasks_for(request.user).select_related('client', 'client__owner', 'requirement', 'assignee', 'coordinator')
            .filter(pk=pk).first())


def _brief_voices(user, requirement):
    qs = requirement.voices.filter(task__isnull=True)
    return qs.filter(visibility='client') if permissions.is_client(user) else qs


def _is_client(request) -> bool:
    return permissions.is_client(request.user)


def _my_client(user):
    access = ClientAccess.objects.select_related('client').filter(user=user).first()
    return access.client if access else None


def _clients_for(user):
    return permissions.scoped(Client.objects.filter(archived_at__isnull=True, merged_into__isnull=True), user, 'clients', 'view') \
        if permissions.has_perm(user, 'clients', 'view') else Client.objects.none()


def _staff_pick_clients(user):
    if permissions.is_super_admin(user):
        return Client.objects.filter(archived_at__isnull=True, merged_into__isnull=True).order_by('display_name')
    return _clients_for(user).order_by('display_name')


# ---------------------------------------------------------------- home

@staff_required
def home(request):
    permissions.require(request.user, MODULE, 'view', request)
    u = request.user
    counts = svc.counts_for(u)
    base = svc.with_thumbs(svc.tasks_for(u).select_related('client', 'assignee', 'coordinator', 'requirement').filter(archived_at__isnull=True), u)
    ctx = {'counts': counts, 'is_client': _is_client(request), 'today': india.today()}
    if ctx['is_client']:
        ctx['waiting'] = list(base.filter(status='client_review').order_by('-status_changed_at')[:12])
        ctx['recent'] = list(base.order_by('-last_activity_at')[:12])
        ctx['client'] = _my_client(u)
        from crm.modules.portal.services import amount_due
        ctx['due'] = amount_due(u)
        return render(request, 'crm/studio/client_home.html', ctx)
    mine = permissions.has_perm(u, MODULE, 'assign') or permissions.has_perm(u, MODULE, 'approve')
    if mine:
        ctx['attention'] = list(base.filter(Q(status='internal_review') | Q(status='revision_requested') |
                                            Q(status='new', assignee__isnull=True) | Q(status='clarification') |
                                            Q(status__in=ACTIVE, deadline__lt=india.today()) | svc.ready_to_deliver_q()).order_by('deadline', '-priority', 'id')[:15])
    if permissions.has_perm(u, MODULE, 'edit'):
        queue = list(base.filter(Q(status__in=('assigned', 'editing', 'changes_internal', 'revision_requested', 'revision_in_progress')) | svc.needs_production_q(),
                                 assignee=u).order_by('deadline', '-priority', 'id')[:30])
        if queue or not mine:               # a coordinator or administrator sees the queue only when something is assigned to them
            ctx['queue'] = queue
    if permissions.is_super_admin(u) or permissions.has_perm(u, MODULE, 'override'):
        ctx['approvals_waiting'] = list(base.filter(Q(status='supervisor_review') | Q(awaiting_ok=True)).exclude(status='cancelled').order_by('status_changed_at')[:30])
    if mine:
        ctx['extras'] = list(packages.pending_for(u)[:10])
        ctx['extras_total'] = packages.pending_for(u).count()
    ctx['recent'] = list(base.order_by('-last_activity_at')[:10])
    ctx['can_upload'] = permissions.has_perm(u, MODULE, 'create')
    ctx['can_pick_clients'] = ctx['can_upload'] and _staff_pick_clients(u).exists()
    ctx['can_team'] = _can_see_team(u)
    return render(request, 'crm/studio/home.html', ctx)


def _can_see_team(user) -> bool:
    return permissions.has_perm(user, MODULE, 'assign') or permissions.has_scope(user, MODULE, 'view', 'team')


# ---------------------------------------------------------------- the photo list

def _editor_choices(request):
    return [(u.pk, u.get_full_name() or u.get_username()) for u in svc.assignees_for()]


def _coordinator_choices(request):
    from django.contrib.auth import get_user_model
    ids = set(WorkTask.objects.exclude(coordinator__isnull=True).values_list('coordinator_id', flat=True))
    return [(u.pk, u.get_full_name() or u.get_username()) for u in get_user_model().objects.filter(pk__in=ids).order_by('first_name')]


def _client_choices(request):
    return [(c.pk, c.display_name) for c in _staff_pick_clients(request.user)[:400]]


class WorkList(ListPage):
    model = WorkTask
    module = MODULE
    template_name = 'crm/studio/list.html'
    title = 'All tasks'
    search_fields = ('number__icontains', 'title__icontains', 'client__display_name__icontains', 'requirement__number__icontains')
    select_related = ('client', 'assignee', 'coordinator', 'requirement')
    default_sort = '-updated'
    sort_fields = {'updated': ('last_activity_at', 'Last update'), 'created': ('created_at', 'Created'), 'deadline': ('deadline', 'Deadline'),
                   'client': ('client__display_name', 'Client')}
    staff_filters = [
        Filter('status', 'Status', [(k, l) for k, l in STATUSES if k not in svc.RETIRED_STATUSES]),
        Filter('category', 'Kind of work', CATEGORIES),
        Filter('priority', 'Priority', PRIORITIES),
        Filter('client', 'Client', _client_choices, lookup='client_id'),
        Filter('assignee', 'Assigned to', _editor_choices, lookup='assignee_id'),
        Filter('coordinator', 'Coordinator', _coordinator_choices, lookup='coordinator_id'),
    ]
    client_filters = [Filter('status', 'Status', [(k, v) for k, v in CLIENT_LABELS.items()], apply=lambda qs, v, r: qs.filter(status=v))]
    all_quick = {
        'attention': ('Needs my action', lambda qs, r: qs.filter(Q(status='internal_review') | Q(status='revision_requested') | Q(status='clarification') |
                                                                 Q(status='new', assignee__isnull=True) | svc.ready_to_deliver_q())),
        'deliver': ('Ready to deliver', lambda qs, r: qs.filter(svc.ready_to_deliver_q())),
        'production': ('Waiting for production files', lambda qs, r: qs.filter(svc.needs_production_q())),
        'mine': ('Mine', lambda qs, r: qs.filter(Q(assignee=r.user) | Q(coordinator=r.user) | Q(client__owner=r.user))),
        'active': ('In progress', lambda qs, r: qs.filter(status__in=ACTIVE)),
        'overdue': ('Overdue', lambda qs, r: qs.filter(status__in=ACTIVE, deadline__lt=india.today())),
        'unassigned': ('Not assigned', lambda qs, r: qs.filter(status__in=('new', 'clarification'), assignee__isnull=True)),
        'review': ('Internal review', lambda qs, r: qs.filter(status='internal_review')),
        'approval': ('Supervisor approval', lambda qs, r: qs.filter(Q(status='supervisor_review') | Q(awaiting_ok=True)).exclude(status='cancelled')),
        'internal': ('Internal tasks', lambda qs, r: qs.filter(client__isnull=True)),
        'engineering': ('Development and QA', lambda qs, r: qs.filter(category__in=ENGINEERING)),
        'client': ('With the client', lambda qs, r: qs.filter(status='client_review')),
        'revisions': ('Revisions', lambda qs, r: qs.filter(status__in=('revision_requested', 'revision_in_progress'))),
        'done': ('Approved or delivered', lambda qs, r: qs.filter(status__in=('approved', 'delivered'))),
        'cancelled': ('Cancelled', lambda qs, r: qs.filter(status='cancelled')),
        'removed': ('Removed', lambda qs, r: qs),
    }
    client_quick = ('client', 'revisions', 'done', 'cancelled')
    export_name = 'tasks'
    export_columns = [('Number', 'number'), ('Submission', lambda a: a.requirement.number), ('Client', lambda a: a.client_name),
                      ('Title', 'title'), ('Status', lambda a: a.status_label), ('Priority', lambda a: a.get_priority_display()),
                      ('Kind of work', lambda a: a.get_category_display()), ('Assigned to', lambda a: svc.name_of(a.assignee) if a.assignee else ''), ('Coordinator', lambda a: svc.name_of(a.coordinator) if a.coordinator else ''),
                      ('Deadline', 'deadline'), ('Revisions', 'revision_count'), ('Sent', 'created_at')]

    @property
    def filters(self):
        return self.client_filters if _is_client(self.request) else self.staff_filters

    @property
    def quick_filters(self):
        if _is_client(self.request):
            return {k: v for k, v in self.all_quick.items() if k in self.client_quick}
        return self.all_quick

    def base_queryset(self):
        qs = svc.with_thumbs(svc.tasks_for(self.request.user), self.request.user)
        qs = qs.select_related(*self.select_related)
        if self.request.GET.get('quick') == 'removed' and not _is_client(self.request):
            return qs.filter(archived_at__isnull=False)
        return qs.filter(archived_at__isnull=True)

    def apply_filters(self, qs):
        """Cancelled tasks stay out of the list unless asked for: a search finds them, and so do the Cancelled
        and Removed views and the Status filter."""
        qs = super().apply_filters(qs)
        g = self.request.GET
        self.hiding = not (g.get('q', '').strip() or g.get('quick') in ('cancelled', 'removed') or g.get('status', '').strip())
        return qs.exclude(status='cancelled') if self.hiding else qs

    def extra_context(self, qs):
        u = self.request.user
        return {'is_client': _is_client(self.request), 'can_upload': permissions.has_perm(u, MODULE, 'create'), 'hiding': getattr(self, 'hiding', False),
                'search_placeholder': 'Search number, title or client', 'statuses': STATUSES}


# ---------------------------------------------------------------- my tasks: the page people live on

MINE_TABS = [('to_me', 'To me'), ('by_me', 'By me'), ('approve', 'To approve')]
ROW_VERBS = {'approve_task', 'decline_task', 'start', 'finish', 'changes', 'send_supervisor', 'send_client', 'complete', 'deliver', 'resume', 'ready'}
ROW_FORMS = {'finish': ('note', 'What was done?'), 'changes': ('reason', 'What should change?'), 'decline_task': ('reason', 'Why not?')}


def _can_approve_any(user) -> bool:
    return permissions.is_super_admin(user) or permissions.has_perm(user, MODULE, 'override')


def _rows_for(user, tasks):
    """What each row can do, taken from the same rules as the task's own page so the two can never disagree."""
    svc.annotate_seen(tasks, user)
    pools = {}
    for t in tasks:
        kinds = svc.actor_kinds(user, t)
        t.row_steps = []
        for s in _steps(user, t, kinds, None):
            if s['verb'] in ('start', 'finish') and t.assignee_id != user.pk:
                continue                                    # on a list, starting and finishing belong to the person doing it
            if s['verb'] in ROW_VERBS:
                field, ask = ROW_FORMS.get(s['verb'], ('', ''))
                t.row_steps.append({**s, 'field': field, 'ask': ask})
        t.reassign_to = []
        if 'C' in kinds and permissions.has_perm(user, MODULE, 'assign') and t.status not in ('approved', 'scheduled', 'delivered', 'cancelled', 'on_hold'):
            key = (t.category, t.client_id is None or 'S' in kinds)
            if key not in pools:
                pools[key] = list(svc.assignable(user, t))
            t.reassign_to = pools[key]
    return tasks


@staff_required
def mine(request):
    permissions.require(request.user, MODULE, 'view', request)
    if _is_client(request):
        return redirect('crm:studio_home')
    u = request.user
    tabs = [t for t in MINE_TABS if t[0] != 'approve' or _can_approve_any(u)]
    keys = [k for k, _ in tabs]
    counts = {k: svc.my_tasks(u, k).filter(svc.open_q()).count() for k in keys}
    tab = request.GET.get('tab', '')
    if tab not in keys:
        # open on what needs them: approvals waiting, else their own work, else what they gave out
        tab = 'approve' if counts.get('approve') else ('to_me' if counts['to_me'] or not counts['by_me'] else 'by_me')
    finished = request.GET.get('show') == 'done' and tab != 'approve'
    qs = svc.my_tasks(u, tab).select_related('client', 'client__owner', 'assignee', 'assigned_by', 'created_by', 'coordinator', 'requirement')
    qs = qs.exclude(svc.open_q()) if finished else qs.filter(svc.open_q())
    tasks = _rows_for(u, list(qs.order_by('-last_activity_at')[:100]))
    tasks.sort(key=lambda t: (not t.is_new, not t.is_updated))
    can_create = permissions.has_perm(u, MODULE, 'create')
    return render(request, 'crm/studio/mine.html', {
        'tabs': [(k, label, counts[k]) for k, label in tabs], 'tab': tab, 'finished': finished, 'tasks': tasks,
        'can_create': can_create,
        'back': reverse('crm:studio_mine') + f'?tab={tab}' + ('&show=done' if finished else ''), 'stamp': _stamp(u)})


def _stamp(user) -> str:
    """Changes whenever anything on this person's task lists does: a new task, a reassignment, a status, a comment."""
    import hashlib
    h = hashlib.sha1()
    for key, _ in MINE_TABS:
        if key == 'approve' and not _can_approve_any(user):
            continue
        rows = svc.my_tasks(user, key).filter(svc.open_q()).order_by('pk').values_list('pk', 'last_activity_at', 'status', 'assignee_id', 'awaiting_ok')[:300]
        h.update(f'{key}:{list(rows)}'.encode())
    return h.hexdigest()


@staff_required
@require_GET
@never_cache
def mine_live(request):
    """Asked every few seconds by an open My tasks page. The middleware does not count it as the person being active."""
    u = request.user
    if _is_client(request) or not permissions.has_perm(u, MODULE, 'view'):
        raise Http404
    return JsonResponse({'v': _stamp(u)})


# ---------------------------------------------------------------- creating a task: one form, whatever the task is

TASK_TYPES = [('other', 'General'), ('photo_edit', 'Photo editing'), ('creative', 'Design'), ('video', 'Video'),
              ('advertisement', 'Ads'), ('website', 'Website'), ('campaign', 'Campaign'), ('development', 'Development'), ('bug', 'Bug'),
              ('qa', 'QA / testing'), ('meeting', 'Meeting')]


def _task_form(request, *, category='other', values=None, error='') -> dict:
    """Everything the task form needs to draw itself, empty or with what the person had already typed."""
    u = request.user
    can_direct = _can_approve_any(u)
    can_assign = permissions.has_perm(u, MODULE, 'assign')
    if values is None:
        wanted = request.GET.get('client', '')
        values = {'priority': 'normal', 'source': 'whatsapp', 'client': wanted if wanted.isdigit() else 'none', 'category': category}
        if request.GET.get('title') or request.GET.get('description'):     # "Create task" from a Team Chat message
            values.update(title=request.GET.get('title', '')[:200], description=request.GET.get('description', '')[:4000], source='other')
    return {
        'values': values, 'error': error, 'can_direct': can_direct, 'can_assign': can_assign,
        'people': svc.assignees_for('other', internal=True) if can_assign else [], 'clients': list(_staff_pick_clients(u)[:500]),
        'types': TASK_TYPES, 'priorities': PRIORITIES, 'sources': [s for s in SOURCES if s[0] != 'portal'], 'today': india.today(),
        'coordinators': _coordinator_choices_for_form() if can_direct else [], 'voice_max': storage.max_voice_seconds()}


def _create_task(request, category=None):
    """The one place a colleague's task is made, from the New task popup (or its page), for a client or not, with files or without."""
    u, p = request.user, request.POST
    on_list = p.get('from') == 'mine'
    category = category or p.get('category') or 'other'
    can_direct = _can_approve_any(u)
    values = _form_values(request, category)
    values['category'] = category
    values['source'] = p.get('source') or 'other'
    values['client'] = p.get('client') or 'none'
    values['preferred_deadline'] = p.get('preferred_deadline') or p.get('due', '')
    wants_json = request.headers.get('x-requested-with') == 'XMLHttpRequest'
    try:
        if category not in dict(CATEGORIES):
            raise svc.WorkError('Choose the type of task.')
        client = None
        if values['client'] != 'none':
            client = next((c for c in _staff_pick_clients(u)[:500] if str(c.pk) == values['client']), None)
            if client is None:
                raise svc.WorkError('Choose the client from the list, or "Our own team".')
        assignee = None
        if permissions.has_perm(u, MODULE, 'assign'):
            who = p.get('assignee')
            if who == '' or (who is None and on_list):
                raise svc.WorkError('Choose who this task is for.')
            if who and who != 'later':
                assignee = svc.assignees_for(category, internal=True).filter(pk=who).first() if who.isdigit() else None
                if assignee is None:
                    raise svc.WorkError('Choose who to assign this to from the list.')
        voice = None
        if request.FILES.get('voice'):
            voice = storage.check_voice(request.FILES['voice'], p.get('voice_seconds'))
        coordinator = None
        if can_direct and values['coordinator'].isdigit():
            coordinator = _coordinator_choices_for_form().filter(pk=int(values['coordinator'])).first()
        req = svc.create_requirement(
            client=client, actor=u, category=category, title=values['title'], description=values['description'],
            platforms=values['platforms'], preferred_deadline=_date(values['preferred_deadline']), priority=values['priority'],
            links=values['links'].splitlines(), brief=values['answers'], skip_brief=not any(k.startswith('b_') for k in p),
            photos=request.FILES.getlist('reference_photos'), voice=voice, source=values['source'], requested_by=values['requested_by'],
            coordinator=coordinator, coordinator_note=values['coordinator_note'], supervisor_note=values['supervisor_note'] if can_direct else '',
            needs_approval=values['needs_approval'] if can_direct else True,        # only a supervisor can raise work that skips them
            ask_ok=not can_direct, quick=True,
            meeting_at=_when(values['meeting_at']) if category == 'meeting' else None, meeting_place=values['meeting_place'], assignee=assignee)
    except (svc.WorkError, storage.WorkFileError) as exc:
        if wants_json:
            return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
        if on_list:
            messages.error(request, str(exc))
            return redirect('crm:studio_mine')
        return render(request, 'crm/studio/new_task.html', {'tf': _task_form(request, values=values, error=str(exc))})
    task = req.tasks.get()
    svc.mark_seen(u, task)
    line = f'{task.number} is with {svc.name_of(assignee)}.' if assignee else f'{task.number} was created.'
    line += svc.plan_line(task)
    if task.awaiting_ok:
        line += ' Waiting for a supervisor to approve it.'
    stay = wants_json and p.get('stay') == '1'              # the popup stays on the page it was opened from and says it there
    if not stay:
        messages.success(request, line)
    if on_list:
        url = reverse('crm:studio_mine') + ('?tab=to_me' if assignee is not None and assignee.pk == u.pk else '?tab=by_me')
    else:
        url = reverse('crm:studio_detail', args=[task.pk])
    if wants_json:
        return JsonResponse({'ok': True, 'url': url, 'number': task.number, 'message': line,
                             'task_url': reverse('crm:studio_detail', args=[task.pk]), 'files_url': reverse('crm:studio_task_file', args=[task.pk])})
    return redirect(url)


@staff_required
@require_POST
def task_file(request, pk):
    """One file for a task just created. The form sends them one after another."""
    if _is_client(request):
        raise Http404
    task = _asset(request, pk)
    if task is None:
        return JsonResponse({'ok': False, 'error': 'That task is not available.'}, status=404)
    upload_ = _upload_of(request)
    if upload_ is None:
        return JsonResponse({'ok': False, 'error': 'No file came through. Try again.'}, status=400)
    try:
        svc.add_task_file(task, request.user, upload_)
    except (svc.WorkError, storage.WorkFileError) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    except PermissionDenied:
        return JsonResponse({'ok': False, 'error': 'You cannot add files to this task.'}, status=403)
    return JsonResponse({'ok': True})


# ---------------------------------------------------------------- uploading

@staff_required
def upload(request):
    permissions.require(request.user, MODULE, 'create', request)
    u = request.user
    if not _is_client(request):
        wanted = request.GET.get('client', '')
        return redirect(reverse('crm:studio_new') + '?type=photo_edit' + (f'&client={wanted}' if wanted.isdigit() else ''))
    client = _my_client(u)
    clients = [client] if client else []
    return render(request, 'crm/studio/upload.html', {
        'is_client': True, 'clients': clients, 'client': client,
        'max_mb': int(storage.settings.CRM_IMAGE_MAX_MB), 'voice_max': storage.max_voice_seconds(), 'min_note': storage.MIN_NOTE})


@staff_required
@require_POST
def upload_file(request):
    """One photo of a batch. JSON in and out so the page can show progress and retry a single file."""
    u = request.user
    try:
        permissions.require(u, MODULE, 'create', request)
        if _is_client(request):
            client = _my_client(u)
        else:
            client = get_object_or_404(_staff_pick_clients(u), pk=request.POST.get('client') or 0)
        if client is None:
            raise svc.WorkError('Your login is not linked to a client yet. Ask us to fix it.')
        file = request.FILES.get('file')
        if file is None:
            raise svc.WorkError('No photo came through. Try again.')
        task = svc.add_draft_file(client=client, actor=u, batch=request.POST.get('batch', ''), upload=file)
        return JsonResponse({'ok': True, 'id': task.pk, 'name': task.title})
    except (svc.WorkError, storage.WorkFileError) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    except Http404:
        return JsonResponse({'ok': False, 'error': 'Choose the client first.'}, status=400)


@staff_required
@require_POST
def upload_send(request):
    u = request.user
    requirement = Requirement.objects.filter(batch_token=request.POST.get('batch', ''), submitted_by=u).first()
    if requirement is None:
        return JsonResponse({'ok': False, 'error': 'Nothing was uploaded yet. Add photos first.'}, status=400)
    try:
        requirement = svc.submit(requirement, u, request.POST.get('note', ''))
    except svc.WorkError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'url': reverse('crm:studio_requirement', args=[requirement.pk]), 'number': requirement.number})


@staff_required
@require_POST
def upload_voice(request):
    """The client's spoken brief for the batch. One small file, stored as recorded."""
    u = request.user
    try:
        permissions.require(u, MODULE, 'create', request)
        if _is_client(request):
            client = _my_client(u)
        else:
            client = get_object_or_404(_staff_pick_clients(u), pk=request.POST.get('client') or 0)
        if client is None:
            raise svc.WorkError('Your login is not linked to a client yet. Ask us to fix it.')
        file = request.FILES.get('file')
        if file is None:
            raise svc.WorkError('No recording came through. Try again.')
        v = svc.add_draft_voice(client=client, actor=u, batch=request.POST.get('batch', ''), upload=file, seconds=request.POST.get('seconds'))
        return JsonResponse({'ok': True, 'id': v.pk, 'seconds': v.seconds})
    except (svc.WorkError, storage.WorkFileError) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    except Http404:
        return JsonResponse({'ok': False, 'error': 'Choose the client first.'}, status=400)


@staff_required
@require_POST
def voice_post(request, pk):
    """A spoken comment on one photo."""
    task = _asset(request, pk)
    if task is None:
        return JsonResponse({'ok': False, 'error': 'This is not available.'}, status=404)
    try:
        file = request.FILES.get('file')
        if file is None:
            raise svc.WorkError('No recording came through. Try again.')
        voice = storage.check_voice(file, request.POST.get('seconds'))
        svc.comment(task, request.user, request.POST.get('body', ''), visibility=request.POST.get('visibility', 'internal'), voice=voice,
                    files=request.FILES.getlist('files'))
        return JsonResponse({'ok': True})
    except (svc.WorkError, storage.WorkFileError) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)


def _ranged(request, data: bytes, mime: str):
    """Serve bytes with Range support. Safari will not play audio from a server that ignores Range."""
    import re
    size = len(data)
    m = re.match(r'bytes=(\d*)-(\d*)$', request.headers.get('Range', '').strip())
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        else:
            start, end = max(0, size - int(m.group(2))), size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            resp = HttpResponse(status=416)
            resp['Content-Range'] = f'bytes */{size}'
            return resp
        resp = HttpResponse(data[start:end + 1], status=206, content_type=mime)
        resp['Content-Range'] = f'bytes {start}-{end}/{size}'
    else:
        resp = HttpResponse(data, content_type=mime)
    resp['Accept-Ranges'] = 'bytes'
    resp['Cache-Control'] = 'private, no-store'
    return resp


@staff_required
@require_GET
def voice_file(request, pk):
    permissions.require(request.user, MODULE, 'view', request)
    v = WorkVoice.objects.select_related('requirement', 'task').filter(pk=pk).first()
    if v is None or not svc.voice_visible_to(request.user, v):
        raise Http404
    store = storage.get_storage()
    url = store.signed_url(v.storage_key, filename=f'voice-{v.pk}', content_type=v.mime_type)
    if url:
        resp = redirect(url)                 # the storage service streams it, with Range, and the CRM does no work
        resp['Cache-Control'] = 'private, no-store'
        return resp
    if not store.exists(v.storage_key):
        raise Http404
    return _ranged(request, store.read(v.storage_key), v.mime_type)


# ---------------------------------------------------------------- submissions

@staff_required
def requirement_list(request):
    permissions.require(request.user, MODULE, 'view', request)
    subs = (svc.requirements_for(request.user).select_related('client', 'submitted_by').order_by('-submitted_at'))
    term = request.GET.get('q', '').strip()
    if term:
        subs = subs.filter(Q(number__icontains=term) | Q(client__display_name__icontains=term))
    rows = []
    for s in subs[:60]:
        rows.append({'requirement': s, 'progress': svc.progress(s)})
    return render(request, 'crm/studio/requirements.html', {'rows': rows, 'q': term, 'is_client': _is_client(request)})


@staff_required
def requirement_detail(request, pk):
    permissions.require(request.user, MODULE, 'view', request)
    requirement = svc.requirements_for(request.user).select_related('client', 'submitted_by').filter(pk=pk).first()
    if requirement is None:
        return _gone(request, 'This submission')
    tasks = list(svc.with_thumbs(svc.tasks_for(request.user).filter(requirement=requirement).select_related('assignee', 'coordinator'), request.user).order_by('id'))
    u = request.user
    can_coord = not _is_client(request) and permissions.has_perm(u, MODULE, 'approve')
    return render(request, 'crm/studio/requirement.html', {
        'requirement': requirement, 'tasks': tasks, 'progress': svc.progress(requirement), 'is_client': _is_client(request),
        'voice_max': storage.max_voice_seconds(), 'can_coord': can_coord, 'can_assign': can_coord and permissions.has_perm(u, MODULE, 'assign'),
        'editors': svc.assignees_for(requirement.category, internal=requirement.client_id is None) if can_coord else [],
        'assignee_label': svc.assignee_label(requirement.category, internal=requirement.client_id is None), 'priorities': PRIORITIES,
        'events': svc.events_for(u, requirement=requirement).filter(task__isnull=True),
        'brief_voices': _brief_voices(u, requirement), 'today': india.today()})


@staff_required
@require_POST
def requirement_add(request, pk):
    requirement = svc.requirements_for(request.user).filter(pk=pk).first()
    if requirement is None:
        return _gone(request, 'This submission')
    added = 0
    try:
        for f in request.FILES.getlist('files'):
            svc.add_task(requirement, request.user, f)
            added += 1
        messages.success(request, f'{added} photo{"s" if added != 1 else ""} added.') if added else messages.error(request, 'Choose a photo to add.')
    except (svc.WorkError, storage.WorkFileError) as exc:
        messages.error(request, (f'{added} added. ' if added else '') + str(exc))
    return redirect('crm:studio_requirement', pk=requirement.pk)


@staff_required
@require_POST
def requirement_bulk(request, pk):
    requirement = svc.requirements_for(request.user).filter(pk=pk).first()
    if requirement is None:
        return _gone(request, 'This submission')
    ids = [int(i) for i in request.POST.getlist('task') if i.isdigit()]
    tasks = list(svc.tasks_for(request.user).filter(requirement=requirement, pk__in=ids))
    if not tasks:
        messages.error(request, f'Tick the {requirement.noun}s first.')
        return redirect('crm:studio_requirement', pk=requirement.pk)
    editor = svc.assignees_for(requirement.category, internal=requirement.client_id is None).filter(pk=request.POST.get('assignee') or 0).first()
    deadline = _date(request.POST.get('deadline'))
    priority = request.POST.get('priority') or None
    if editor is None:
        messages.error(request, f'Choose {svc.assignee_label(requirement.category).lower()}.')
    else:
        n = svc.assign_many(tasks, editor, request.user, deadline=deadline, priority=priority, reason=request.POST.get('reason', ''))
        messages.success(request, f'{n} {requirement.noun}{"s" if n != 1 else ""} assigned to {svc.name_of(editor)}.') if n else messages.error(
            request, f'Nothing was assigned. The {requirement.noun}s may already be with someone or finished.')
    return redirect('crm:studio_requirement', pk=requirement.pk)


def _date(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


# ---------------------------------------------------------------- one photo

@staff_required
def detail(request, pk):
    permissions.require(request.user, MODULE, 'view', request)
    task = _asset(request, pk)
    if task is None:
        return _gone(request)
    u = request.user
    client_view = _is_client(request)
    opened_at = None
    if not client_view:
        svc.mark_seen(u, task)
        svc.annotate_seen([task], u)
        opened_at = task.opened_at
    kinds = svc.actor_kinds(u, task)
    versions = list(svc.versions_for(u, task).select_related('uploaded_by'))
    original = next((v for v in reversed(versions) if v.kind == 'original' and v.superseded_at is None), None) or (versions[0] if versions else None)
    # 'reference' pictures a client attached to a design or video request are not 'the photo'; the picture panel still lists them
    edits = [v for v in versions if v.kind == 'edit']
    latest_edit = edits[-1] if edits else None
    steps = _steps(u, task, kinds, latest_edit)
    internal = task.client_id is None
    import json
    notes = list(svc.notes_for(u, task))
    questions = list(svc.questions_for(u, task))
    for q in questions:
        q.can_answer = q.is_open and svc.can_answer(u, q)
        q.can_close = q.is_open and not client_view and (q.asked_by_id == u.pk or 'C' in kinds)
    for v in versions:
        v.can_dl = svc.client_can_download(v) if client_view else True
        v.can_decide = client_view and svc.can_decide_image(u, v)
    upload_kinds = _upload_kinds(task, kinds)
    open_files = sum(1 for v in versions if v.kind == 'edit' and v.draft == task.open_draft)
    replaced_ids = {n.replaces_id for n in notes if n.replaces_id}
    for n in notes:
        n.edit_json = json.dumps({'id': n.pk, 'kind': n.kind, 'body': n.body})
    ctx = {
        'sel_start': latest_edit.pk if latest_edit else (original.pk if original else 0),
        'task': task, 'opened_at': opened_at, 'is_client': client_view, 'kinds': kinds, 'versions': versions, 'original': original, 'latest_edit': latest_edit,
        'events': svc.thread_for(u, task, base=request.build_absolute_uri('/').rstrip('/')), 'steps': steps,
        'can_coord': 'C' in kinds, 'is_editor': 'E' in kinds, 'is_owner_client': 'K' in kinds,
        'can_assign': 'C' in kinds and permissions.has_perm(u, MODULE, 'assign'),
        'editors': svc.assignable(u, task) if 'C' in kinds else [], 'assignee_label': svc.assignee_label(task.category, internal=internal),
        'can_record_test': bool(kinds & {'C', 'E'}), 'test_results': TEST_RESULTS,
        'share_text': '' if client_view else svc.share_message(task, request.build_absolute_uri(svc.url_for(task))),
        'priorities': PRIORITIES, 'version_kinds': VERSION_KINDS,
        'is_supervisor': 'S' in kinds, 'notes': notes, 'replaced_ids': replaced_ids, 'note_kinds': svc.writable_note_kinds(u, task),
        'brief': task.requirement.brief if task.requirement.brief else [], 'source_label': dict(SOURCES).get(task.requirement.source, ''),
        'stage_choices': [(k, l) for k, l in STATUSES if k != task.status and k not in svc.RETIRED_STATUSES
                          and (task.has_client_step or k not in svc.CLIENT_ONLY_STAGES)], 'noun': svc.noun(task),
        'my_acks': set(task.notes.filter(acks__user=u).values_list('pk', flat=True)) if not client_view else set(),
        'label': task.client_label if client_view else task.status_label, 'dev_words': DEV_WORDS.get(task.category, {}),
        'tone': task.client_tone if client_view else task.tone,
        'siblings': list(svc.tasks_for(u).filter(requirement=task.requirement).exclude(pk=task.pk).values('pk', 'number', 'status')[:30]) if not client_view else [],
        'today': india.today(), 'progress': svc.progress(task.requirement),
        'can_comment': True, 'can_attach': svc.can_attach(u, task), 'max_post_files': svc.MAX_POST_FILES, 'quick': request.GET.get('quick', ''), 'brief_voices': _brief_voices(u, task.requirement),
        'voice_max': storage.max_voice_seconds(),
        'deliverable': task.deliverable if (task.deliverable_id and not client_view and permissions.has_perm(u, 'deliverables', 'view')) else None,
        'plan_use': svc.plan_allowance(task.client, task.category, timezone.localtime(task.created_at).date()) if not client_view else None,
        'ads': ads.for_task(u, task) if ads.applies(task) and task.has_client_step else [], 'can_ads': task.has_client_step and ads.can_manage(u, task) and not task.archived_at, 'ad_choices': {
            'platforms': ads.AD_PLATFORMS, 'objectives': ads.AD_OBJECTIVES, 'budgets': ads.AD_BUDGETS, 'results': ads.AD_RESULTS, 'costs': ads.AD_COSTS,
            'reach': ads.AD_REACH, 'verdicts': ads.AD_VERDICTS},
        'qa': release.qa_state(task) if not client_view else None, 'can_qa': (not client_view) and release.can_check(u, task) and task.status in ('internal_review', 'changes_internal'),
        'publications': list(task.publications.exclude(status='cancelled') if client_view else task.publications.all()),
        'can_plan': (not client_view) and release.can_plan(u, task) and task.status in ('approved', 'scheduled'),
        'can_publish': (not client_view) and task.has_client_step and release.can_publish(u, task), 'pub_channels': release.PUB_CHANNELS,
        'approvals': list(task.approvals.select_related('recorded_by')) if not client_view else [], 'approval_channels': [c for c in release.APPROVAL_LABELS.items() if c[0] != 'portal'],
        'extras': list(task.extras.all()) if not client_view else [], 'can_decide': packages.can_decide(u, task) if not client_view else False,
        'revisions_left': packages.revisions_left(task) if not client_view else None,
        'can_compare': bool(original and latest_edit and original.is_image and latest_edit.is_image),
        'can_add_file': bool(upload_kinds), 'upload_kinds': upload_kinds, 'file_groups': _file_groups(versions) if not client_view else [],
        'questions': questions, 'open_questions': [q for q in questions if q.is_open], 'can_ask': (not client_view) and svc.can_ask(u, task),
        'open_files': open_files, 'drafts_full': task.drafts_sent >= task.draft_limit,
        'can_allow_draft': 'S' in kinds and task.drafts_sent >= task.draft_limit and task.status in svc.WORK_STAGES + ('revision_requested', 'assigned'),
        'production_count': sum(1 for v in versions if v.kind == 'final'),
        'to_decide': [v for v in versions if v.can_decide],
        'time': svc.time_on(task) if not client_view else None, 'can_time': (not client_view) and svc.can_time(u, task),
        'my_timer': (not client_view) and task.times.filter(user=u, source='auto', ended_at__isnull=True).exists(),
        'watermarked': task.has_client_step,
        'accept': ('image/jpeg,image/png,image/webp,image/heic,image/heif,.heic,.heif' if task.category == 'photo_edit'
                   else 'image/jpeg,image/png,image/webp,image/heic,image/heif,.heic,.heif,' + storage.big_accept()),
        'big_mb': int(storage.settings.CRM_VIDEO_MAX_MB), 'doc_mb': int(storage.settings.CRM_DOC_MAX_MB),
    }
    return render(request, 'crm/studio/detail.html', ctx)


def _upload_kinds(task, kinds) -> list:
    """What this person can add to the task right now: the draft being made, the production files, or a reference."""
    out = []
    if task.archived_at:
        return out
    if kinds & {'E', 'C'} and task.status in svc.WORK_STAGES and task.drafts_sent < task.draft_limit:
        out.append(('edit', f'Draft {task.open_draft}: the work itself' if task.has_client_step else 'The work itself'))
    if kinds & {'E', 'C'} and task.status in svc.PRODUCTION_STAGES:
        out.append(('final', 'Production file: clean, full quality'))
    if 'C' in kinds or (kinds & {'E', 'K'} and task.status not in ('delivered', 'cancelled')):
        out.append(('reference', 'A reference or sample'))
    return out


def _file_groups(versions) -> list:
    """The files under plain headings, newest draft first: the production files, each draft, the references, the original."""
    drafts = {}
    for v in versions:
        if v.kind == 'edit':
            drafts.setdefault(v.draft or 0, []).append(v)
    groups = [('Production files', [v for v in versions if v.kind == 'final'], 'production')]
    groups += [(f'Draft {n}' if n else 'Earlier work', drafts[n], f'draft-{n}') for n in sorted(drafts, reverse=True)]
    groups += [('References', [v for v in versions if v.kind == 'reference'], ''), ('Original', [v for v in versions if v.kind == 'original'], '')]
    return [(h, vs, z) for h, vs, z in groups if vs]


def _a_an(word: str) -> str:
    return ('an ' if word[:1].lower() in 'aeiou' else 'a ') + word.lower()


# The buttons of a development, bug or QA task, in the words of its stages (models.work.ENGINEERING_STAGES).
DEV_WORDS = {
    'development': {'start': 'Start developing', 'finish': 'Send for testing', 'back': 'Back to developing', 'fix': 'Needs a fix',
                    'question': 'What did you build or change?', 'hint': 'What changed, what to test, and links (pull request, preview, build)'},
    'bug': {'start': 'Start fixing', 'finish': 'Send for testing', 'back': 'Back to fixing', 'fix': 'Needs a fix',
            'question': 'What was wrong, and how did you fix it?', 'hint': 'The cause, the fix, how to check it, and any links'},
    'qa': {'start': 'Start testing', 'finish': 'Testing done', 'back': 'Back to testing', 'fix': 'Needs a retest',
           'question': 'What did you test, and what did you find?', 'hint': 'What passed, what failed, and links to the bug tasks or screenshots'},
}


def _steps(user, task, kinds, latest_edit) -> list:
    """The one or two things this person should do next, as buttons. The rest of the controls sit under 'More'."""
    s = task.status
    steps = []
    photo, n = task.category == 'photo_edit', task.noun
    if task.archived_at:
        return steps
    if task.awaiting_ok and s != 'cancelled':                # nothing happens to it until a supervisor has said yes
        if 'S' in kinds:
            steps = [{'verb': 'approve_task', 'label': 'Approve task', 'style': 'btn-primary'},
                     {'verb': 'decline_task', 'label': 'Decline', 'style': 'btn-secondary', 'modal': 'decline'}]
        return steps
    client_step = task.has_client_step
    words = DEV_WORDS.get(task.category, {})
    who = svc.assignee_label(task.category, internal=task.client_id is None).lower()
    draft = f'Draft {task.drafts_sent}' if task.drafts_sent else ''
    if 'K' in kinds and s == 'client_review':
        steps += [{'verb': 'approve', 'label': f'Approve {draft}' if draft else 'Approve', 'style': 'btn-primary',
                   'confirm': f'Approve {draft}? We will then prepare the final files for you.' if draft else f'Approve this {n} as final?'},
                  {'verb': 'revision', 'label': 'Ask for a change', 'style': 'btn-secondary', 'modal': 'revision'}]
    if s == 'delivered' and 'C' in kinds:                  # approved work is final; a coordinator reopens it only for a real mistake
        steps.append({'verb': 'revision', 'label': 'Reopen for changes', 'style': 'btn-secondary', 'modal': 'revision'})
    if 'E' in kinds or 'C' in kinds:
        if s == 'assigned' and task.assignee_id:
            if task.is_meeting:
                steps.append({'verb': 'finish', 'label': 'The meeting is done', 'style': 'btn-primary', 'modal': 'finish'})
            else:
                steps.append({'verb': 'start', 'label': words.get('start') or ('Start editing' if photo else 'Start work'), 'style': 'btn-primary'})
                if not client_step:
                    steps.append({'verb': 'finish', 'label': words.get('finish', 'Work is done'), 'style': 'btn-secondary', 'modal': 'finish'})
        if s == 'revision_requested' and task.assignee_id:
            steps.append({'verb': 'start', 'label': 'Start the revision', 'style': 'btn-primary'})
        if s in ('editing', 'revision_in_progress', 'changes_internal'):
            if client_step:
                steps += _draft_steps(task)
            elif s != 'changes_internal':
                steps.append({'verb': 'finish', 'label': 'The meeting is done' if task.is_meeting else words.get('finish', 'Work is done'), 'style': 'btn-primary', 'modal': 'finish'})
            if s == 'changes_internal':
                steps.append({'verb': 'start', 'label': words.get('back') or ('Back to editing' if photo else 'Back to work'), 'style': 'btn-secondary' if client_step else 'btn-primary'})
    send_back = {'verb': 'changes', 'label': 'Send back for changes', 'style': 'btn-secondary', 'modal': 'changes'}
    approve_label = 'Approve and send to client' if client_step else 'Approve'
    may_approve = 'S' in kinds and (task.assignee_id != user.pk or permissions.is_super_admin(user))
    if 'C' in kinds:
        if s in ('new', 'clarification') and not task.assignee_id:
            steps.append({'verb': 'assign', 'label': f'Assign to {_a_an(who)}', 'style': 'btn-primary', 'modal': 'assign'})
        if s == 'clarification':
            steps.append({'verb': 'ready', 'label': 'Question answered', 'style': 'btn-secondary'})
        if s == 'internal_review':
            send = {'verb': 'send_client', 'style': 'btn-primary', 'label': 'Send to client',
                    'confirm': 'Send this edited photo to the client now?' if photo else f'Send this {n} to the client now?'}
            done = {'verb': 'complete', 'style': 'btn-primary', 'label': 'Mark completed'}
            if task.needs_approval and not may_approve:
                steps.append({'verb': 'send_supervisor', 'label': 'Send to supervisor for approval', 'style': 'btn-primary'})
            elif client_step:
                steps.append({**send, 'label': approve_label} if task.needs_approval else send)
            else:
                steps.append({**done, 'label': 'Approve'} if task.needs_approval else done)
            steps.append({**send_back, 'label': words.get('fix') or ('Ask for changes' if who == 'person' else f'Ask {who} for changes')})
        if s == 'approved':
            if client_step:
                has_production = task.versions.filter(kind='final').exists()
                steps.append({'verb': 'deliver', 'label': 'Deliver to the client', 'style': 'btn-primary' if has_production or 'E' not in kinds else 'btn-secondary',
                              'confirm': 'Deliver now? The client gets the production files and the approved draft without the watermark.' if has_production
                              else 'No production files were added. Deliver the approved draft as it is? The client gets it without the watermark.'})
            else:
                steps.append({**send_back, 'label': 'Reopen'} if words else send_back)
        if s == 'on_hold':
            steps.append({'verb': 'resume', 'label': 'Resume', 'style': 'btn-primary'})
        if s == 'client_review':
            steps.append({'verb': 'client_for', 'label': 'Record client decision', 'style': 'btn-secondary', 'modal': 'client_for'})
    if client_step and s in svc.PRODUCTION_STAGES and kinds & {'E', 'C'}:
        has_production = task.versions.filter(kind='final').exists()
        steps.insert(0 if 'E' in kinds else len(steps), {'verb': 'upload', 'label': 'Add more production files' if has_production else 'Upload production files',
                                                           'style': 'btn-primary' if 'E' in kinds and not has_production else 'btn-secondary', 'modal': 'upload'})
    if task.category == 'qa' and task.is_active and kinds & {'C', 'E'}:
        steps.append({'verb': 'test', 'label': 'Record test result', 'style': 'btn-secondary', 'modal': 'test'})
    if 'E' in kinds and svc.can_ask(user, task):
        steps.append({'verb': 'ask', 'label': 'Ask a question', 'style': 'btn-secondary', 'modal': 'ask'})
    if s == 'supervisor_review' and 'S' in kinds:
        if may_approve:
            steps.append({'verb': 'send_client' if client_step else 'complete', 'label': approve_label, 'style': 'btn-primary',
                          'confirm': f'Approve this and send the {n} to the client now?' if client_step else f'Approve this {n} as completed?'})
        steps.append(send_back)
    return steps


def _draft_steps(task) -> list:
    """While a draft is being made: upload it, then submit it. Once submitted it is sealed and the next files start the next draft."""
    n = task.open_draft
    files = task.versions.filter(kind='edit', draft=n).count()
    if files:
        return [{'verb': 'send_review', 'label': f'Submit Draft {n} for review', 'style': 'btn-primary',
                 'confirm': f'Submit Draft {n} ({files} file{"s" if files != 1 else ""}) for review? It cannot be changed after this: '
                            f'any changes go into Draft {n + 1}.'},
                {'verb': 'upload', 'label': f'Add more to Draft {n}', 'style': 'btn-secondary', 'modal': 'upload'}]
    if task.drafts_sent >= task.draft_limit:
        return []
    return [{'verb': 'upload', 'label': f'Upload Draft {n}', 'style': 'btn-primary', 'modal': 'upload'}]


def _upload_of(request, name='file'):
    f = request.FILES.get(name)
    if f is None:
        raise svc.WorkError('Choose a file to upload.')
    return f


def _act_start(request, a):
    to = 'revision_in_progress' if a.status == 'revision_requested' else 'editing'
    svc.transition(a, to, request.user)
    return 'Editing started.' if a.category == 'photo_edit' else 'Work started.'


def _act_simple(to, message, reason_field=None):
    def run(request, a):
        svc.transition(a, to, request.user, reason=request.POST.get(reason_field or 'reason', ''))
        return message
    return run


def _act_upload(request, a):
    kind = request.POST.get('kind', 'edit')
    note = request.POST.get('note', '')
    review = bool(request.POST.get('send_for_review')) and kind == 'edit'
    v = svc.upload_version(a, request.user, _upload_of(request), kind=kind, note=note, send_for_review=review,
                           position=request.POST.get('position'), total=request.POST.get('total'), share=bool(request.POST.get('share')))
    if review:
        return f'Draft {v.draft} was sent for review.' if v.draft else 'Uploaded and sent for review.'
    return {'edit': f'Added to Draft {v.draft}.' if v.draft else 'Uploaded.', 'final': 'Production file added.'}.get(kind, 'Reference added.')


def _act_timer_start(request, a):
    svc.timer(a, request.user, True)
    return 'Your timer is running on this task.'


def _act_timer_stop(request, a):
    svc.timer(a, request.user, False)
    return 'Your timer is paused.'


def _act_time_add(request, a):
    svc.add_time(a, request.user, request.POST.get('minutes'), request.POST.get('note', ''))
    return 'Time added.'


def _act_ask(request, a):
    svc.ask_question(a, request.user, request.POST.get('body', ''), audience=request.POST.get('audience', 'team'))
    return 'Your question was sent.' + (' The client was told.' if request.POST.get('audience') == 'client' else ' The team was told.')


def _question_of(a, request):
    q = a.questions.filter(pk=request.POST.get('question') or 0).first()
    if q is None:
        raise svc.WorkError('That question is no longer there.')
    return q


def _act_answer(request, a):
    svc.answer_question(_question_of(a, request), request.user, request.POST.get('answer', ''), files=request.FILES.getlist('files'))
    return 'Answer sent.'


def _act_question_close(request, a):
    svc.close_question(_question_of(a, request), request.user)
    return 'Question closed.'


def _act_allow_draft(request, a):
    svc.allow_more_drafts(a, request.user, request.POST.get('reason', ''))
    return 'One more draft is allowed.'


def _act_assign(request, a):
    editor = svc.assignable(request.user, a).filter(pk=request.POST.get('assignee') or 0).first()
    svc.assign(a, editor, request.user, deadline=_date(request.POST.get('deadline')), priority=request.POST.get('priority') or None,
               reason=request.POST.get('reason', ''))
    return f'Assigned to {svc.name_of(editor)}.'


def _act_finish(request, a):
    svc.transition(a, 'internal_review', request.user, note=request.POST.get('note', '').strip())
    return 'Sent for review.'


def _act_meeting(request, a):
    svc.set_meeting(a, request.user, _when(request.POST.get('meeting_at')), request.POST.get('meeting_place', ''))
    return 'Meeting updated.'


def _act_test(request, a):
    svc.record_test_result(a, request.user, request.POST.get('result', ''), request.POST.get('note', ''))
    return 'Test result recorded.'


def _act_approval_rule(on):
    def run(request, a):
        svc.set_needs_approval(a, request.user, on)
        return 'A supervisor now has to approve this.' if on else 'This no longer needs a supervisor.'
    return run


def _act_approve_task(request, a):
    svc.approve_creation(a, request.user)
    return f'{a.number} is approved. Work can start.'


def _act_decline_task(request, a):
    svc.decline_creation(a, request.user, request.POST.get('reason', ''))
    return f'{a.number} was declined.'


def _act_priority(request, a):
    svc.set_priority(a, request.user, request.POST.get('priority', ''), reason=request.POST.get('reason', ''))
    return 'Priority updated.'


def _act_deadline(request, a):
    svc.set_deadline(a, request.user, _date(request.POST.get('deadline')), reason=request.POST.get('reason', ''))
    return 'Deadline updated.'


def _act_instructions(request, a):
    svc.set_instructions(a, request.user, request.POST.get('text', ''), internal=False, reason=request.POST.get('reason', ''))
    return 'Instructions updated. The assignee and the client were told.'


def _act_internal(request, a):
    svc.set_instructions(a, request.user, request.POST.get('text', ''), internal=True, reason=request.POST.get('reason', ''))
    return 'Team instructions updated.'


def _act_coordinator(request, a):
    from django.contrib.auth import get_user_model
    user = get_user_model().objects.filter(pk=request.POST.get('user') or 0, is_active=True).first()
    svc.set_coordinator(a, user, request.user, reason=request.POST.get('reason', ''))
    return 'Coordinator updated.'


def _act_comment(request, a):
    files = request.FILES.getlist('files')
    daylog = bool(request.POST.get('daylog'))
    svc.comment(a, request.user, request.POST.get('body', ''), visibility=request.POST.get('visibility', 'internal'), files=files, daylog=daylog)
    return "Today's work added." if daylog else ('Message sent.' if files else 'Comment added.')


def _act_replace(request, a):
    svc.replace_original(a, request.user, _upload_of(request), reason=request.POST.get('reason', ''))
    return 'The photo was replaced. The old file stays in the history.'


def _act_archive(request, a):
    svc.archive(a, request.user, request.POST.get('reason', ''))
    return f'The {a.noun} was removed from the lists. Nothing was deleted.'


def _act_restore(request, a):
    svc.restore(a, request.user, request.POST.get('reason', ''))
    return f'The {a.noun} was restored.'


def _act_client_for(request, a):
    decision = request.POST.get('decision')
    reason = request.POST.get('reason', '')
    evidence = {'channel': request.POST.get('channel', ''), 'given_by': request.POST.get('given_by', ''), 'file': request.FILES.get('evidence')}
    if decision == 'approved':
        svc.transition(a, 'approved', request.user, reason=reason, evidence=evidence)
        return 'Recorded as approved by the client.'
    svc.transition(a, 'revision_requested', request.user, reason=reason, evidence=evidence)
    return 'Recorded as a revision request from the client.'


def _act_intervene(request, a):
    svc.intervene(a, request.POST.get('to', ''), request.user, reason=request.POST.get('reason', ''))
    return 'You stepped in. Everyone on the task was told, and it is on the record.'


def _act_supervisor(request, a):
    from django.contrib.auth import get_user_model
    user = get_user_model().objects.filter(pk=request.POST.get('user') or 0, is_active=True).first()
    svc.set_supervisor(a, user, request.user, reason=request.POST.get('reason', ''))
    return 'Supervisor updated.'


def _act_extra(request, a):
    extra = a.extras.filter(pk=request.POST.get('extra') or 0).first()
    if extra is None:
        raise svc.WorkError('That item is no longer there.')
    packages.decide(extra, request.user, request.POST.get('decision', ''), request.POST.get('note', ''))
    return 'Recorded.'


def _when(value):
    """A date and time typed into a browser box (2026-12-01T18:30), read as local time."""
    from datetime import datetime
    from django.utils import timezone
    try:
        return timezone.make_aware(datetime.fromisoformat((value or '').strip())) if (value or '').strip() else None
    except ValueError:
        raise svc.WorkError('Choose a valid date and time.')


def _act_qa(request, a):
    results = {}
    for item in release.items_for(a.category):
        results[item.pk] = (bool(request.POST.get(f'qa_{item.pk}')), request.POST.get(f'qa_note_{item.pk}', ''))
    state = release.record_qa(a, request.user, results)
    return f'Checked: {state["passed"]} of {state["total"]} passed.' + ('' if state['complete'] else ' It cannot go to the client until every check passes.')


def _act_publish_plan(request, a):
    release.schedule(a, request.user, channel=request.POST.get('channel', ''), planned_at=_when(request.POST.get('planned_at')), note=request.POST.get('note', ''))
    return 'Publishing planned.'


def _publication(a, request):
    pub = a.publications.filter(pk=request.POST.get('publication') or 0).first()
    if pub is None:
        raise svc.WorkError('That publishing plan is no longer there.')
    return pub


def _act_publish_done(request, a):
    release.mark_published(_publication(a, request), request.user, url=request.POST.get('url', ''), note=request.POST.get('note', ''))
    return 'Marked as published.'


def _act_publish_cancel(request, a):
    release.cancel_publication(_publication(a, request), request.user, request.POST.get('reason', ''))
    return 'Publishing cancelled.'


def _act_ad_add(request, a):
    ad = ads.create(a, request.user, name=request.POST.get('name', ''), platform=request.POST.get('platform', ''), objective=request.POST.get('objective', ''),
                    budget=request.POST.get('budget', ''), budget_type=request.POST.get('budget_type', 'total'), starts_on=_date(request.POST.get('starts_on')),
                    ends_on=_date(request.POST.get('ends_on')), audience=request.POST.get('audience', ''), manager_url=request.POST.get('manager_url', ''),
                    note=request.POST.get('note', ''))
    return f'"{ad.name}" was added.'


def _ad_of(a, request):
    ad = a.ad_records.filter(pk=request.POST.get('ad') or 0).first()
    if ad is None:
        raise svc.WorkError('That ad is no longer there.')
    return ad


def _act_ad_status(request, a):
    ad = ads.set_status(_ad_of(a, request), request.user, request.POST.get('to', ''), request.POST.get('reason', ''))
    return f'"{ad.name}" is now {ad.get_status_display().lower()}.'


def _act_ad_checkin(request, a):
    ad = _ad_of(a, request)
    ads.check_in(ad, request.user, results=request.POST.get('results', ''), cost=request.POST.get('cost', ''), reach=request.POST.get('reach', ''),
                 verdict=request.POST.get('verdict', ''), note=request.POST.get('note', ''))
    return f'Check-in saved for "{ad.name}".'


def _act_resume(request, a):
    svc.resume(a, request.user, request.POST.get('reason', ''))
    return 'Resumed.'


ACTIONS = {
    'start': _act_start,
    'upload': _act_upload,
    'ask': _act_ask,
    'answer': _act_answer,
    'question_close': _act_question_close,
    'allow_draft': _act_allow_draft,
    'assign': _act_assign,
    'approve_task': _act_approve_task,
    'decline_task': _act_decline_task,
    'priority': _act_priority,
    'deadline': _act_deadline,
    'instructions': _act_instructions,
    'internal': _act_internal,
    'coordinator': _act_coordinator,
    'comment': _act_comment,
    'replace': _act_replace,
    'archive': _act_archive,
    'restore': _act_restore,
    'client_for': _act_client_for,
    'resume': _act_resume,
    'extra': _act_extra,
    'qa': _act_qa,
    'ad_add': _act_ad_add,
    'ad_status': _act_ad_status,
    'ad_checkin': _act_ad_checkin,
    'publish_plan': _act_publish_plan,
    'publish_done': _act_publish_done,
    'publish_cancel': _act_publish_cancel,
    'intervene': _act_intervene,
    'supervisor': _act_supervisor,
    'send_review': _act_simple('internal_review', 'Sent for internal review.'),
    'send_client': _act_simple('client_review', 'Sent to the client for review.'),
    'send_supervisor': _act_simple('supervisor_review', 'Sent to the supervisor for approval.'),
    'complete': _act_simple('approved', 'Completed.'),
    'finish': _act_finish,
    'meeting': _act_meeting,
    'test': _act_test,
    'approval_on': _act_approval_rule(True),
    'approval_off': _act_approval_rule(False),
    'changes': _act_simple('changes_internal', 'Sent back for changes.'),
    'approve': _act_simple('approved', 'Approved. Thank you.'),
    'revision': _act_simple('revision_requested', 'We have your request.', 'what'),
    'clarify': _act_simple('clarification', 'The client was asked.'),
    'ready': _act_simple('new', 'Answered. It is waiting to be assigned.'),
    'hold': _act_simple('on_hold', 'Put on hold.'),
    'cancel': _act_simple('cancelled', 'Cancelled.'),
    'reopen': _act_simple('new', 'Reopened.'),
    'deliver': _act_simple('delivered', 'Marked delivered. The client was told.'),
    'timer_start': _act_timer_start,
    'timer_stop': _act_timer_stop,
    'time_add': _act_time_add,
}


@staff_required
@require_POST
def action(request, pk, verb):
    permissions.require(request.user, MODULE, 'view', request)
    task = _asset(request, pk)          # a client never gets a removed photo here; staff do, so they can restore it
    if task is None:
        return _gone(request)
    fn = ACTIONS.get(verb)
    if fn is None:
        raise Http404
    # Several photos are sent one by one by the page, which needs a plain answer for each instead of a redirect.
    one_by_one = verb == 'upload' and request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    try:
        done = fn(request, task)
    except (svc.WorkError, storage.WorkFileError) as exc:
        if one_by_one:
            return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
        messages.error(request, str(exc))
    else:
        if one_by_one:
            return JsonResponse({'ok': True, 'message': done})
        messages.success(request, done)
    back = request.POST.get('next', '')
    if back.startswith(reverse('crm:studio_mine')) and not _is_client(request):     # pressed on a row in My tasks: stay there
        fresh = _asset(request, task.pk)
        if fresh is not None:
            svc.mark_seen(request.user, fresh)
        return redirect(back)
    return redirect(reverse('crm:studio_detail', args=[task.pk]) + '#timeline')


# ---------------------------------------------------------------- files

def _proof_name(v) -> str:
    return f'{v.code.lstrip("#")}-preview.jpg'


def _serve(request, version, key, *, download=False, cache=0, mime=None, name=None):
    store = storage.get_storage()
    name = name or version.original_name
    mime = mime or (version.mime_type if key == version.storage_key else 'image/jpeg')
    url = store.signed_url(key, filename=name, content_type=mime, download=download)
    if url:
        resp = redirect(url)
    else:
        if not store.exists(key):
            return _gone(request, 'This file')
        resp = FileResponse(store.open(key), content_type=mime, as_attachment=download, filename=name)
    resp['Cache-Control'] = f'private, max-age={cache}' if cache else 'private, no-store'
    return resp


def _version(request, pk):
    v = WorkVersion.objects.select_related('task', 'task__client').filter(pk=pk).first()
    if v is None or not svc.version_visible_to(request.user, v):
        return None
    return v


@staff_required
@require_GET
def file(request, pk):
    permissions.require(request.user, MODULE, 'view', request)
    v = _version(request, pk)
    if v is None:
        return _gone(request, 'This file')
    download = request.GET.get('dl') == '1'
    if download and not svc.can_download(request.user, v):
        messages.info(request, f'{v.code} can be downloaded once you approve it.')
        return redirect('crm:studio_image', pk=v.pk)
    if svc.needs_proof(request.user, v) or (request.GET.get('proof') == '1' and v.kind == 'edit' and v.is_image):
        # a client sees draft pictures watermarked; the team can take the watermarked copy to send on WhatsApp
        try:
            key = svc.ensure_proof(v)
        except Exception:
            logger.exception('Could not make the watermarked copy of %s', v.pk)
            return _gone(request, 'This file')
        if download:
            audit.log('work.downloaded', v.task, actor=request.user, changes={'version': v.number, 'kind': v.kind, 'watermarked': True})
        return _serve(request, v, key, download=download, mime='image/jpeg', name=_proof_name(v))
    if download:
        audit.log('work.downloaded', v.task, actor=request.user, changes={'version': v.number, 'kind': v.kind})
        return _serve(request, v, v.storage_key, download=True, name=v.download_name)
    if v.media in ('video', 'audio') and not storage.get_storage().signed_url(v.storage_key):     # no bucket: serve with Range so it plays and seeks
        store = storage.get_storage()
        if not store.exists(v.storage_key):
            return _gone(request, 'This file')
        return _ranged(request, store.read(v.storage_key), v.mime_type)
    if v.preview_key:                 # a HEIC photo is shown as its JPEG copy; Download gives the untouched original
        return _serve(request, v, v.preview_key, mime='image/jpeg')
    return _serve(request, v, v.storage_key)


@staff_required
@require_GET
def thumb(request, pk):
    permissions.require(request.user, MODULE, 'view', request)
    v = _version(request, pk)
    if v is None or not v.is_image:
        raise Http404
    if svc.needs_proof(request.user, v):
        try:
            return _serve(request, v, svc.ensure_proof(v), cache=300, mime='image/jpeg', name=_proof_name(v))
        except Exception:
            logger.exception('Could not make the watermarked copy of %s', v.pk)
            raise Http404
    return _serve(request, v, v.thumb_key or v.storage_key, cache=300)


# ---------------------------------------------------------------- one picture: its own page, its decision, its link

def _neighbours(versions, v):
    i = next((n for n, x in enumerate(versions) if x.pk == v.pk), 0)
    return (versions[i - 1] if i > 0 else None), (versions[i + 1] if i + 1 < len(versions) else None), i + 1


@staff_required
@never_cache
def image_view(request, pk):
    """One file on its own page: big, with its code (#125-V3), what it is, the client's decision, and the buttons that fit the person:
    download, share, and for the client approve or ask for changes."""
    permissions.require(request.user, MODULE, 'view', request)
    v = _version(request, pk)
    if v is None:
        return _gone(request, 'This file')
    u, task = request.user, v.task
    client_view = _is_client(request)
    same = [x for x in svc.versions_for(u, task) if x.kind == v.kind and (v.kind != 'edit' or x.draft == v.draft)]
    prev, nxt, position = _neighbours(same, v)
    if v.kind == 'edit':
        group = f'Draft {v.draft}' if v.draft else 'Earlier work'
    else:
        group = dict(VERSION_KINDS).get(v.kind, 'File')
    share = request.build_absolute_uri(svc.share_path(v)) if v.is_image and not task.archived_at and task.status != 'cancelled' else ''
    return render(request, 'crm/studio/image.html', {
        'v': v, 'task': task, 'is_client': client_view, 'prev': prev, 'next': nxt, 'position': position, 'count': len(same), 'group': group,
        'can_dl': svc.can_download(u, v), 'can_decide': svc.can_decide_image(u, v), 'share_url': share,
        'watermarked': svc.needs_proof(u, v), 'pending': [x for x in same if x.kind == 'edit' and x.client_visible and not x.decision],
        'pins': list(svc.pins_for(u, v)), 'can_pin': svc.can_pin(u, v),
        'can_resolve': bool(svc.actor_kinds(u, task) & {'E', 'C'}),
    })


@staff_required
@require_POST
def image_pin(request, pk):
    permissions.require(request.user, MODULE, 'view', request)
    v = _version(request, pk)
    if v is None:
        return _gone(request, 'This file')
    try:
        svc.add_pin(v, request.user, request.POST.get('x'), request.POST.get('y'), request.POST.get('body', ''))
        messages.success(request, 'Comment pinned.')
    except svc.WorkError as exc:
        messages.error(request, str(exc))
    return redirect('crm:studio_image', pk=v.pk)


@staff_required
@require_POST
def pin_resolve(request, pk):
    from crm.models import WorkPin
    permissions.require(request.user, MODULE, 'view', request)
    pin = WorkPin.objects.select_related('version', 'version__task').filter(pk=pk).first()
    if pin is None or not svc.version_visible_to(request.user, pin.version):
        return _gone(request, 'This comment')
    svc.resolve_pin(pin, request.user)
    messages.success(request, f'Point {pin.number} is marked done.')
    return redirect('crm:studio_image', pk=pin.version_id)


@staff_required
def time_report(request):
    """Time spent on tasks this month (or another month): by person, by client, and the tasks that took longest."""
    permissions.require(request.user, MODULE, 'view', request)
    if _is_client(request):
        raise Http404
    today = india.today()
    try:
        year, month = (int(x) for x in request.GET.get('month', f'{today:%Y-%m}').split('-'))
        start = date(year, month, 1)
    except (ValueError, TypeError):
        start = today.replace(day=1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    prev = (start - timedelta(days=1)).replace(day=1)
    return render(request, 'crm/studio/time.html', {'report': svc.time_report(request.user, start, end), 'start': start,
                                                    'prev': prev, 'next': end if end <= today else None,
                                                    'everyone': permissions.has_perm(request.user, MODULE, 'assign') or permissions.is_super_admin(request.user)})


@staff_required
@require_POST
def image_decide(request, pk):
    permissions.require(request.user, MODULE, 'view', request)
    v = _version(request, pk)
    if v is None:
        return _gone(request, 'This file')
    decision = request.POST.get('decision', '')
    try:
        svc.decide_image(v, request.user, decision, request.POST.get('reason', ''), request.POST.get('suggestion', ''))
    except svc.WorkError as exc:
        messages.error(request, str(exc))
        return redirect('crm:studio_image', pk=v.pk)
    v.task.refresh_from_db()
    if decision == 'approved':
        messages.success(request, f'You approved {v.code}. You can download it now.')
    else:
        messages.success(request, f'We have your changes for {v.code}. The designer will work on them.')
    if v.task.status != 'client_review':
        messages.info(request, 'Every picture of this draft has your decision. Thank you.')
        return redirect('crm:studio_detail', pk=v.task_id)
    nxt = next((x for x in svc.versions_for(request.user, v.task) if x.kind == 'edit' and x.draft == v.draft and x.client_visible
                and not x.decision and x.pk != v.pk), None)
    return redirect('crm:studio_image', pk=nxt.pk) if nxt else redirect('crm:studio_detail', pk=v.task_id)


@staff_required
@require_GET
def draft_zip(request, pk):
    """The team takes a whole draft, or every production file, in one ZIP with each file under its code."""
    permissions.require(request.user, MODULE, 'view', request)
    task = _asset(request, pk)
    if task is None or _is_client(request):
        raise Http404
    which = request.GET.get('group', '')
    versions = list(svc.versions_for(request.user, task))
    if which == 'production':
        files, label = [v for v in versions if v.kind == 'final'], 'production'
    elif which.startswith('draft-') and which[6:].isdigit():
        n = int(which[6:])
        files, label = [v for v in versions if v.kind == 'edit' and (v.draft or 0) == n], f'draft-{n}'
    else:
        raise Http404
    if not files:
        raise Http404
    import tempfile
    import zipfile
    store = storage.get_storage()
    buf = tempfile.SpooledTemporaryFile(max_size=50 * 1024 * 1024)
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_STORED) as z:       # pictures are already compressed
        for v in files:
            if store.exists(v.storage_key):
                z.writestr(v.download_name, store.read(v.storage_key))
    buf.seek(0)
    audit.log('work.downloaded', task, actor=request.user, changes={'zip': label, 'files': len(files)})
    resp = FileResponse(buf, content_type='application/zip', as_attachment=True, filename=f'{(task.number or str(task.pk)).lstrip("#")}-{label}.zip')
    resp['Cache-Control'] = 'private, no-store'
    return resp


def _public_version(request, token):
    from crm.core import ratelimit
    from crm.core.middleware import client_ip
    if not ratelimit.hit('public-image', client_ip(request) or '', limit=120, window_seconds=60):
        return None, HttpResponse('Too many requests. Try again in a minute.', status=429)
    v = svc.by_share_token(token)
    if v is None:
        raise Http404
    return v, None


@require_GET
def public_image(request, token):
    """The shared link: anyone who has it sees the picture, always watermarked, with a big preview in WhatsApp. Approving or
    downloading needs signing in."""
    v, refused = _public_version(request, token)
    if refused:
        return refused
    from crm.models import CompanySettings
    company = CompanySettings.get()
    image_url = request.build_absolute_uri(reverse('crm:studio_public_image_file', args=[token]))
    return render(request, 'crm/studio/public_image.html', {
        'v': v, 'company': company, 'image_url': image_url, 'page_url': request.build_absolute_uri(),
        'open_url': request.build_absolute_uri(reverse('crm:studio_image', args=[v.pk])),
        'title': f'{v.code} · {v.label or dict(VERSION_KINDS).get(v.kind, "Image")}',
    })


@require_GET
def public_image_file(request, token):
    v, refused = _public_version(request, token)
    if refused:
        return refused
    store = storage.get_storage()
    try:                                   # a link can travel anywhere, so it always shows the watermarked copy, never the original
        key = svc.ensure_proof(v)
    except Exception:
        logger.exception('Could not make the watermarked copy of %s', v.pk)
        raise Http404
    if not store.exists(key):
        raise Http404
    resp = HttpResponse(store.read(key), content_type='image/jpeg')
    resp['Cache-Control'] = 'public, max-age=600'
    resp['X-Robots-Tag'] = 'noindex'
    return resp


# ---------------------------------------------------------------- one shared update: the link that goes into WhatsApp

def _public_post(request, token):
    from crm.core import ratelimit
    from crm.core.middleware import client_ip
    if not ratelimit.hit('public-post', client_ip(request) or '', limit=120, window_seconds=60):
        return None, HttpResponse('Too many requests. Try again in a minute.', status=429)
    e = svc.post_from_token(token)
    if e is None:
        raise Http404
    return e, None


@require_GET
def public_post(request, token):
    """A shared update, opened from WhatsApp without signing in: what was said, the voice message, the pictures (watermarked), and below
    it every step of the work so far, the way the client sees it. Approving or downloading needs signing in."""
    e, refused = _public_post(request, token)
    if refused:
        return refused
    from crm.models import CompanySettings
    task = e.task
    steps = svc.thread_for(None, task, public=True)
    shared = next(x for x in steps if x.pk == e.pk)
    first = next((v for v in shared.files if v.is_image), None)
    return render(request, 'crm/studio/public_post.html', {
        'e': shared, 'task': task, 'steps': steps, 'token': token, 'company': CompanySettings.get(),
        'page_url': request.build_absolute_uri(),
        'image_url': request.build_absolute_uri(reverse('crm:studio_public_post_file', args=[token, first.pk])) if first else '',
        'open_url': request.build_absolute_uri(svc.url_for(task)),
        'title': f'{task.number}: {task.title}',
    })


@require_GET
def public_post_file(request, token, vpk):
    """A picture on a shared update's page. Drafts and production files are always the watermarked copy: a link can travel anywhere."""
    e, refused = _public_post(request, token)
    if refused:
        return refused
    v = e.task.versions.filter(pk=vpk, client_visible=True).first()
    if v is None or not v.is_image:
        raise Http404
    store = storage.get_storage()
    if v.kind in ('edit', 'final'):
        try:
            key, mime = svc.ensure_proof(v), 'image/jpeg'
        except Exception:
            logger.exception('Could not make the watermarked copy of %s', v.pk)
            raise Http404
    else:
        key, mime = (v.preview_key, 'image/jpeg') if v.preview_key else (v.storage_key, v.mime_type)
    if not store.exists(key):
        raise Http404
    resp = HttpResponse(store.read(key), content_type=mime)
    resp['Cache-Control'] = 'public, max-age=600'
    resp['X-Robots-Tag'] = 'noindex'
    return resp


@require_GET
def public_post_voice(request, token, pk):
    e, refused = _public_post(request, token)
    if refused:
        return refused
    voice = WorkVoice.objects.filter(pk=pk, task=e.task, visibility='client').first()
    store = storage.get_storage()
    if voice is None or not store.exists(voice.storage_key):
        raise Http404
    resp = _ranged(request, store.read(voice.storage_key), voice.mime_type)
    resp['X-Robots-Tag'] = 'noindex'
    return resp


# ---------------------------------------------------------------- the team's view

@staff_required
def team(request):
    if not _can_see_team(request.user) or _is_client(request):
        permissions.denied(request.user, MODULE, 'assign', request)
    rows = svc.workload(request.user)
    return render(request, 'crm/studio/team.html', {'rows': rows, 'counts': svc.counts_for(request.user)})


# ---------------------------------------------------------------- client logins (on the client's page)

@staff_required
def client_logins(request, pk):
    permissions.require(request.user, MODULE, 'configure', request)
    client = get_scoped(request, Client, pk, 'clients', 'view')
    ctx = {'client': client}
    if request.method == 'POST':
        verb = request.POST.get('do', '')
        try:
            if verb == 'create':
                user, password = svc.create_client_login(client, request.user, username=request.POST.get('username', ''),
                                                         full_name=request.POST.get('full_name', ''), email=request.POST.get('email', ''))
                ctx['credentials'] = {'username': user.get_username(), 'password': password, 'name': svc.name_of(user)}
            else:
                access = get_object_or_404(ClientAccess, pk=request.POST.get('access') or 0, client=client)
                if verb == 'reset':
                    ctx['credentials'] = {'username': access.user.get_username(), 'password': svc.reset_client_password(access, request.user),
                                          'name': svc.name_of(access.user)}
                elif verb in ('stop', 'start'):
                    svc.set_client_login_active(access, request.user, verb == 'start')
                    messages.success(request, f'Login {"re-enabled" if verb == "start" else "stopped"}.')
                else:
                    raise Http404
        except svc.WorkError as exc:
            messages.error(request, str(exc))
    ctx['accesses'] = list(ClientAccess.objects.filter(client=client).select_related('user').order_by('user__username'))
    ctx['suggest'] = ''.join(ch for ch in client.display_name.lower() if ch.isalnum())[:18]
    return render(request, 'crm/studio/client_logins.html', ctx)


# ================================================================ Phase 2: raising a request, notes, the questions

CATEGORY_HELP = {
    'photo_edit': 'Retouch, cut out, colour-correct and clean up photos.',
    'creative': 'Posters, social posts, banners, brochures, logos.',
    'video': 'Reels, promotional videos, product and event videos.',
    'advertisement': 'Paid ads on Facebook, Instagram, Google and more.',
    'website': 'A new page, a change, a fix or fresh content for the website.',
    'campaign': 'A planned push across several channels.',
    'meeting': 'A meeting with a client, a lead or the team: the day, the time and the place.',
    'other': 'Anything else that needs doing.',
}


@staff_required
def new_request(request):
    """A colleague gets the one task form. A client chooses what kind of request, and is asked that kind's questions."""
    permissions.require(request.user, MODULE, 'create', request)
    if not _is_client(request):
        if request.method == 'POST':
            return _create_task(request)
        kind = request.GET.get('type', '')
        template = 'crm/studio/_task_form.html' if request.GET.get('popup') else 'crm/studio/new_task.html'
        return render(request, template, {'tf': _task_form(request, category=kind if kind in dict(CATEGORIES) else 'other')})
    cards = [{'key': k, 'label': label, 'help': CATEGORY_HELP.get(k, ''),
              'url': reverse('crm:studio_upload') if k == 'photo_edit' else reverse('crm:studio_new_form', args=[k])}
             for k, label in CLIENT_CATEGORIES]
    return render(request, 'crm/studio/new.html', {'cards': cards, 'is_client': True})


def _form_values(request, category):
    p = request.POST
    answers = {}
    for f in briefs.fields_for(category):
        answers[f.key] = p.getlist(f'b_{f.key}') if f.kind == 'multichoice' else p.get(f'b_{f.key}', '')
    return {
        'title': p.get('title', ''), 'description': p.get('description', ''), 'platforms': p.getlist('platforms'), 'priority': p.get('priority', 'normal'),
        'preferred_deadline': p.get('preferred_deadline', ''), 'links': p.get('links', ''), 'source': p.get('source', 'portal'),
        'requested_by': p.get('requested_by', ''), 'coordinator_note': p.get('coordinator_note', ''), 'supervisor_note': p.get('supervisor_note', ''),
        'client': p.get('client', ''), 'coordinator': p.get('coordinator', ''), 'answers': answers,
        'assignee': p.get('assignee', ''), 'meeting_at': p.get('meeting_at', ''), 'meeting_place': p.get('meeting_place', ''),
        'needs_approval': bool(p.get('needs_approval'))}


def _coordinator_choices_for_form():
    from django.contrib.auth import get_user_model
    from crm.models import Role
    codes = [r.code for r in Role.objects.all() if isinstance(r.grants, dict) and (r.grants.get('studio') or {}).get('approve')]
    return (get_user_model().objects.filter(is_active=True).exclude(portal_access__isnull=False)
            .filter(Q(is_superuser=True) | Q(crm_profile__roles__code__in=codes)).distinct().order_by('first_name', 'username'))


@staff_required
def new_request_form(request, category):
    """A client's request, with the questions for that kind of work. A colleague who comes here is given the one task form."""
    permissions.require(request.user, MODULE, 'create', request)
    u = request.user
    if not _is_client(request):
        if category not in dict(CATEGORIES):
            raise Http404
        if request.method == 'POST':
            return _create_task(request, category)
        wanted = request.GET.get('client', '')
        return redirect(reverse('crm:studio_new') + f'?type={category}' + (f'&client={wanted}' if wanted.isdigit() else ''))
    if category == 'photo_edit':
        return redirect('crm:studio_upload')
    labels = dict(CLIENT_CATEGORIES)
    if category not in labels:
        raise Http404
    values = {'priority': 'normal', 'answers': {}, 'platforms': []}
    error, field_errors = '', {}
    if request.method == 'POST':
        values = _form_values(request, category)
        try:
            voice = None
            if request.FILES.get('voice'):
                voice = storage.check_voice(request.FILES['voice'], request.POST.get('voice_seconds'))
            req = svc.create_requirement(
                client=None, actor=u, category=category, title=values['title'], description=values['description'],
                platforms=values['platforms'], preferred_deadline=_date(values['preferred_deadline']), priority=values['priority'],
                links=values['links'].splitlines(), brief=values['answers'], photos=request.FILES.getlist('reference_photos'), voice=voice,
                source='portal', needs_approval=True)
            task = req.tasks.get()
            messages.success(request, f'Request {req.number} was sent.')
            return redirect('crm:studio_detail', pk=task.pk)
        except (svc.WorkError, storage.WorkFileError) as exc:
            error = str(exc)
            _, field_errors = briefs.validate(category, briefs.answers_from_dict(category, values['answers']))
    from .brief_defaults import PLATFORMS
    questions = list(briefs.fields_for(category))
    for q in questions:
        q.value = values['answers'].get(q.key, [] if q.kind == 'multichoice' else '')
        q.error = field_errors.get(q.key, '')
    return render(request, 'crm/studio/new_form.html', {
        'category': category, 'category_label': labels[category], 'questions': questions, 'values': values, 'error': error,
        'is_client': True, 'platforms': PLATFORMS, 'priorities': PRIORITIES, 'today': india.today(),
        'voice_max': storage.max_voice_seconds(), 'min_note': storage.MIN_NOTE, 'help': CATEGORY_HELP.get(category, '')})


@staff_required
@require_POST
def note_post(request, pk):
    task = _asset(request, pk)
    if task is None:
        return _gone(request)
    replaces = WorkNote.objects.filter(pk=request.POST.get('replaces') or 0, task=task).first()
    try:
        svc.add_note(task, request.user, request.POST.get('kind', ''), request.POST.get('body', ''), share=bool(request.POST.get('share')), replaces=replaces)
        messages.success(request, 'Note added.')
    except svc.WorkError as exc:
        messages.error(request, str(exc))
    except PermissionDenied:
        messages.error(request, 'You cannot write that kind of note on this task.')
    return redirect(reverse('crm:studio_detail', args=[task.pk]) + '#notes')


@staff_required
@require_POST
def note_ack(request, pk):
    note = WorkNote.objects.select_related('task').filter(pk=pk).first()
    task = _asset(request, note.task_id) if note else None
    if note is None or task is None:
        return _gone(request)
    try:
        svc.acknowledge(note, request.user, request.POST.get('response', ''))
        messages.success(request, 'Thanks. They can see you have read it.')
    except PermissionDenied:
        messages.error(request, 'You are not on this task.')
    return redirect(reverse('crm:studio_detail', args=[task.pk]) + '#notes')


@staff_required
def brief_settings(request):
    """The questions each kind of request asks. An administrator rewords, adds, reorders and switches them off here."""
    import re
    permissions.require(request.user, MODULE, 'configure', request)
    if _is_client(request):
        raise PermissionDenied
    category = request.GET.get('category') or request.POST.get('category') or 'creative'
    if category not in dict(CLIENT_CATEGORIES):
        category = 'creative'
    if request.method == 'POST':
        verb = request.POST.get('do', '')
        key = (request.POST.get('key') or '').strip().lower()
        try:
            if verb == 'toggle':
                f = get_object_or_404(BriefField, category=category, key=key)
                f.is_active = not f.is_active
                f.save(update_fields=['is_active'])
                audit.log('work.brief_field', f, actor=request.user, changes={'active': f.is_active})
                messages.success(request, f'"{f.label}" is now {"asked" if f.is_active else "switched off"}.')
            elif verb == 'save':
                label = (request.POST.get('label') or '').strip()
                kind = request.POST.get('kind', 'text')
                choices = '\n'.join(c.strip() for c in (request.POST.get('choices') or '').splitlines() if c.strip())
                if not label:
                    raise svc.WorkError('Write the question.')
                if not re.fullmatch(r'[a-z][a-z0-9_]{1,39}', key):
                    key = re.sub(r'[^a-z0-9]+', '_', label.lower()).strip('_')[:40] or 'question'
                    if not key[0].isalpha():
                        key = 'q_' + key
                if kind not in dict(FIELD_KINDS):
                    raise svc.WorkError('Choose what kind of answer this is.')
                if kind in ('choice', 'multichoice') and not choices:
                    raise svc.WorkError('Add the choices, one on each line.')
                try:
                    sort = int(request.POST.get('sort') or 0)
                except ValueError:
                    sort = 0
                f, created = BriefField.objects.update_or_create(category=category, key=key, defaults={
                    'label': label[:200], 'kind': kind, 'choices': choices, 'required': bool(request.POST.get('required')),
                    'help_text': (request.POST.get('help_text') or '')[:300], 'sort': sort, 'is_active': True})
                audit.log('work.brief_field', f, actor=request.user, changes={'created': created, 'label': label})
                messages.success(request, 'Question saved.')
            else:
                raise Http404
        except svc.WorkError as exc:
            messages.error(request, str(exc))
        return redirect(reverse('crm:studio_brief_settings') + f'?category={category}')
    import json
    fields = list(BriefField.objects.filter(category=category))
    for f in fields:
        f.json = json.dumps({'key': f.key, 'label': f.label, 'kind': f.kind, 'choices': f.choices, 'help_text': f.help_text, 'sort': f.sort, 'required': f.required})
    return render(request, 'crm/studio/brief_settings.html', {
        'category': category, 'categories': [(k, l) for k, l in CLIENT_CATEGORIES if k != 'photo_edit'], 'fields': fields,
        'kinds': FIELD_KINDS, 'category_label': dict(CATEGORIES)[category]})


# ---------------------------------------------------------------- big files, sent straight to the bucket

@staff_required
@require_POST
def upload_begin(request, pk):
    """Step one: may this person add this file, and is it acceptable? Answers with a one-time form to post it to the bucket, or says to
    send it the usual way when there is no bucket."""
    task = _asset(request, pk)
    if task is None:
        return JsonResponse({'error': 'This task is not available.'}, status=404)
    try:
        out = svc.begin_upload(task, request.user, name=request.POST.get('name', ''), size=request.POST.get('size', 0), kind=request.POST.get('kind', 'edit'))
    except (svc.WorkError, storage.WorkFileError) as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except PermissionDenied:
        return JsonResponse({'error': 'You cannot add files to this task.'}, status=403)
    return JsonResponse(out)


@staff_required
@require_POST
def upload_finish(request, pk):
    """Step two: the file is in the bucket. Check it, add it to the task."""
    task = _asset(request, pk)
    if task is None:
        return JsonResponse({'error': 'This task is not available.'}, status=404)
    try:
        v = svc.finish_upload(task, request.user, request.POST.get('token', ''), note=request.POST.get('note', ''),
                              send_for_review=bool(request.POST.get('send_for_review')), share=bool(request.POST.get('share')))
    except (svc.WorkError, storage.WorkFileError) as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except PermissionDenied:
        return JsonResponse({'error': 'You cannot add files to this task.'}, status=403)
    messages.success(request, 'Uploaded and sent for review.' if request.POST.get('send_for_review') and v.kind == 'edit' else 'Uploaded.')
    return JsonResponse({'ok': True, 'next': reverse('crm:studio_detail', args=[task.pk]) + '#timeline'})


# ---------------------------------------------------------------- packages

@staff_required
def package_list(request):
    """What each client's agreement covers: how many a month and how many revisions. Anyone who may configure the studio edits these;
    coordinators and supervisors see how much of the month is used."""
    u = request.user
    if _is_client(request):
        raise PermissionDenied
    can_edit = permissions.has_perm(u, MODULE, 'configure')
    if not can_edit:
        permissions.require(u, MODULE, 'approve', request)
    if request.method == 'POST':
        if not can_edit:
            raise PermissionDenied
        client = _staff_pick_clients(u).filter(pk=request.POST.get('client') or 0).first()
        package = WorkPackage.objects.filter(pk=request.POST.get('package') or 0).first()
        try:
            if client is None:
                raise svc.WorkError('Choose the client.')
            if request.POST.get('do') == 'off' and package is not None:
                packages.save_package(actor=u, client=package.client, category=package.category, title=package.title, monthly_quantity=package.monthly_quantity,
                                      revisions_included=package.revisions_included, unlimited_revisions=package.revisions_included is None,
                                      starts_on=package.starts_on, ends_on=package.ends_on, note=package.note, package=package, is_active=False, contract=package.contract)
                messages.success(request, 'Package switched off. Work for this client is no longer checked against it.')
            else:
                packages.save_package(
                    actor=u, client=client, category=request.POST.get('category', ''), title=request.POST.get('title', ''),
                    monthly_quantity=request.POST.get('monthly_quantity') or 0, revisions_included=request.POST.get('revisions_included'),
                    unlimited_revisions=bool(request.POST.get('unlimited_revisions')), starts_on=_date(request.POST.get('starts_on')),
                    ends_on=_date(request.POST.get('ends_on')), note=request.POST.get('note', ''), package=package,
                    contract=client.contracts.filter(status__in=('active', 'suspended')).order_by('-start_date', '-id').first() if request.POST.get('follow_contract') else None)
                messages.success(request, 'Package saved.')
        except svc.WorkError as exc:
            messages.error(request, str(exc))
        return redirect(reverse('crm:studio_packages') + (f'?client={client.pk}' if client else ''))
    import json
    qs = WorkPackage.objects.select_related('client', 'contract').filter(client__in=_staff_pick_clients(u))
    only = request.GET.get('client')
    if only and only.isdigit():
        qs = qs.filter(client_id=int(only))
    rows = []
    for p in qs.order_by('-is_active', 'client__display_name', 'category')[:300]:
        rows.append({'p': p, 'use': packages.usage(p) if p.is_active else None, 'category': p.get_category_display(),
                     'json': json.dumps({'package': p.pk, 'client': p.client_id, 'category': p.category, 'title': p.title, 'monthly_quantity': p.monthly_quantity,
                                         'revisions_included': 2 if p.revisions_included is None else p.revisions_included,
                                         'unlimited_revisions': p.revisions_included is None, 'starts_on': p.starts_on.isoformat() if p.starts_on else '',
                                         'ends_on': p.ends_on.isoformat() if p.ends_on else '', 'note': p.note, 'follow_contract': p.contract_id is not None})})
    return render(request, 'crm/studio/packages.html', {
        'rows': rows, 'clients': list(_staff_pick_clients(u)[:400]), 'categories': CLIENT_CATEGORIES, 'can_edit': can_edit, 'only': only or '',
        'month': india.today()})


@staff_required
@require_GET
def evidence_file(request, pk):
    """The proof attached to a decision a team member recorded for the client. Team only; the client never gets this address."""
    permissions.require(request.user, MODULE, 'view', request)
    if _is_client(request):
        raise Http404
    ap = WorkApproval.objects.select_related('task').filter(pk=pk).first()
    if ap is None or not ap.evidence_key or not svc.can_view(request.user, ap.task):
        return _gone(request, 'This file')
    store = storage.get_storage()
    url = store.signed_url(ap.evidence_key, filename=ap.evidence_name, content_type=ap.evidence_mime, download=True)
    if url:
        return redirect(url)
    if not store.exists(ap.evidence_key):
        return _gone(request, 'This file')
    return FileResponse(store.open(ap.evidence_key), content_type=ap.evidence_mime, as_attachment=True, filename=ap.evidence_name)


@staff_required
def qa_settings(request):
    """The checks made before work goes to the client, for each kind of work. An administrator words, orders and switches them off here."""
    permissions.require(request.user, MODULE, 'configure', request)
    if _is_client(request):
        raise PermissionDenied
    category = request.GET.get('category') or request.POST.get('category') or 'creative'
    if category not in dict(CLIENT_CATEGORIES) or category == 'photo_edit':
        category = 'creative'
    if request.method == 'POST':
        try:
            if request.POST.get('do') == 'toggle':
                item = get_object_or_404(QaItem, pk=request.POST.get('item') or 0, category=category)
                item.is_active = not item.is_active
                item.save(update_fields=['is_active'])
                audit.log('work.qa_item', item, actor=request.user, changes={'active': item.is_active})
                messages.success(request, f'"{item.label}" is now {"checked" if item.is_active else "switched off"}.')
            else:
                label = (request.POST.get('label') or '').strip()
                if not label:
                    raise svc.WorkError('Write the check.')
                try:
                    sort = int(request.POST.get('sort') or 0)
                except ValueError:
                    sort = 0
                item = QaItem.objects.filter(pk=request.POST.get('item') or 0, category=category).first()
                if item is None:
                    item = QaItem(category=category)
                item.label, item.sort, item.is_active = label[:200], sort, True
                item.save()
                audit.log('work.qa_item', item, actor=request.user, changes={'label': label})
                messages.success(request, 'Check saved.')
        except svc.WorkError as exc:
            messages.error(request, str(exc))
        return redirect(reverse('crm:studio_qa_settings') + f'?category={category}')
    import json
    items = list(QaItem.objects.filter(category=category))
    for i in items:
        i.json = json.dumps({'item': i.pk, 'label': i.label, 'sort': i.sort})
    return render(request, 'crm/studio/qa_settings.html', {
        'category': category, 'categories': [(k, l) for k, l in CLIENT_CATEGORIES if k != 'photo_edit'], 'items': items, 'category_label': dict(CATEGORIES)[category]})


@staff_required
def escalation_list(request):
    """What is stuck: late, unclaimed, unanswered or unchecked. Each stays here until the problem is gone."""
    u = request.user
    if _is_client(request):
        raise PermissionDenied
    permissions.require(u, MODULE, 'approve', request)
    if request.method == 'POST':
        exc = OperationalException.objects.filter(pk=request.POST.get('escalation') or 0, kind__in=WORK_EXCEPTIONS).first()
        try:
            if exc is None:
                raise svc.WorkError('This is already closed.')
            monthly.record_action(exc, u, request.POST.get('text', ''))
            messages.success(request, 'Recorded on the task.')
        except svc.WorkError as err:
            messages.error(request, str(err))
        return redirect('crm:studio_escalations')
    rows = monthly.escalations_for(u)
    return render(request, 'crm/studio/escalations.html', {'rows': rows, 'critical': sum(1 for r in rows if r['exc'].severity == 'critical')})


AD_VIEWS = {'live': 'Live', 'check': 'Need a check-in', 'below': 'Below target'}


@staff_required
def ad_list(request):
    """Live ads, the ones nobody has checked lately, and the ones doing worse than hoped."""
    u = request.user
    if _is_client(request):
        raise PermissionDenied
    permissions.require(u, MODULE, 'view', request)
    show = request.GET.get('show') if request.GET.get('show') in AD_VIEWS else 'live'
    if show == 'below':
        chosen = ads.below_target(u)
    else:
        qs = ads.needing_check(u) if show == 'check' else ads.live_ads_for(u)
        chosen = list(qs.select_related('task', 'task__client', 'task__assignee')[:300])
    rows = [{'ad': a, 'latest': a.latest_checkin()} for a in chosen]
    return render(request, 'crm/studio/ad_list.html', {'rows': rows, 'show': show, 'views': AD_VIEWS.items()})
