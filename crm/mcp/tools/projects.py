"""Project, task and ticket tools. Tasks are the Task Centre's: one task engine for all work."""
from __future__ import annotations

from datetime import date

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError

from crm.core import permissions
from crm.mcp import context, helpers, serialize
from crm.modules.projects import services as svc

PROJECT_FIELDS = ('name', 'client', 'manager', 'status', 'start_date', 'due_date', 'created_at')
TASK_FIELDS = ('number', 'title', 'client', 'category', 'status', 'assignee', 'deadline', 'priority', 'created_at')
TICKET_FIELDS = ('client', 'subject', 'status', 'priority', 'assignee', 'created_at')


def register(mcp):
    @helpers.sync_tool(mcp)
    def list_projects(status: str = '', limit: int = 50) -> list[dict]:
        """List projects, optionally filtered by status (planned/active/on_hold/closed/cancelled)."""
        from crm.models import Project
        user = context.current_user()
        qs = permissions.scoped(Project.objects.all(), user, 'projects', 'view')
        if status:
            qs = qs.filter(status=status)
        return serialize.rows(qs.order_by('-id'), PROJECT_FIELDS, limit=limit)

    @helpers.sync_tool(mcp)
    def create_project(client_id: int, name: str, manager_username: str, start_date_iso: str,
                       due_date_iso: str = '') -> dict:
        """Create a project for a client. manager_username must be an existing CRM user."""
        from crm.models import Client
        user = context.current_user()
        permissions.require(user, 'projects', 'create')
        client = helpers.get_scoped(user, Client, client_id, 'clients', 'view')
        manager = get_user_model().objects.get(username=manager_username)
        p = svc.create_project(user, client=client, name=name, manager=manager,
                               start_date=date.fromisoformat(start_date_iso),
                               due_date=date.fromisoformat(due_date_iso) if due_date_iso else None)
        return serialize.row(p, PROJECT_FIELDS)

    @helpers.sync_tool(mcp)
    def add_project_member(project_id: int, username: str, allocation_percent: int = 100) -> dict:
        """Add a team member to a project."""
        from crm.models import Project
        user = context.current_user()
        p = helpers.get_scoped(user, Project, project_id, 'projects', 'edit')
        member = get_user_model().objects.get(username=username)
        svc.add_member(p, user, user=member, allocation_percent=allocation_percent)
        return {'ok': True}

    # ---- tasks: every task lives in the Task Centre (design, video, ads, websites, meetings, the team's own work)

    @helpers.sync_tool(mcp)
    def list_tasks(status: str = '', client_id: int = 0, assignee_username: str = '', open_only: bool = True, limit: int = 100) -> list[dict]:
        """List Task Centre tasks the current user may see. Filter by status (e.g. new, assigned, editing, internal_review,
        client_review, revision_requested, approved, delivered), client, or assignee. open_only hides finished work."""
        from crm.modules.studio import services as studio
        user = context.current_user()
        qs = studio.tasks_for(user).filter(archived_at__isnull=True).select_related('client', 'assignee')
        if status:
            qs = qs.filter(status=status)
        elif open_only:
            qs = qs.filter(studio.open_q())
        if client_id:
            qs = qs.filter(client_id=client_id)
        if assignee_username:
            qs = qs.filter(assignee__username=assignee_username)
        return serialize.rows(qs.order_by('deadline', '-id'), TASK_FIELDS, limit=limit)

    @helpers.sync_tool(mcp)
    def create_task(title: str, client_id: int = 0, category: str = 'other', description: str = '', assignee_username: str = '',
                    due_date_iso: str = '', priority: str = 'normal') -> dict:
        """Create a task in the Task Centre. client_id 0 means the team's own work. category is one of photo_edit, creative, video,
        advertisement, website, campaign, other. A client's design task is counted against their monthly plan."""
        from crm.models import Client
        from crm.modules.studio import services as studio
        user = context.current_user()
        permissions.require(user, 'studio', 'create')
        client = helpers.get_scoped(user, Client, client_id, 'clients', 'view') if client_id else None
        assignee = get_user_model().objects.get(username=assignee_username) if assignee_username else None
        try:
            req = studio.create_requirement(client=client, actor=user, category=category, title=title, description=description,
                                            preferred_deadline=date.fromisoformat(due_date_iso) if due_date_iso else None, priority=priority,
                                            source='other', requested_by='BEE', skip_brief=True, quick=True, assignee=assignee,
                                            ask_ok=not (permissions.is_super_admin(user) or permissions.has_perm(user, 'studio', 'override')))
        except studio.WorkError as exc:
            raise ValueError(str(exc))
        return serialize.row(req.tasks.get(), TASK_FIELDS)

    @helpers.sync_tool(mcp)
    def set_task_status(task_id: int, status: str, reason: str = '') -> dict:
        """Move a Task Centre task to another status, by the same rules as the task page (who may make each move, and a reason
        where one is needed, e.g. for cancelled, on_hold, revision_requested)."""
        from crm.models import WorkTask
        from crm.modules.studio import services as studio
        user = context.current_user()
        task = studio.tasks_for(user).filter(pk=task_id).first()
        if task is None:
            raise ValueError('No such task, or you cannot see it.')
        try:
            studio.transition(task, status, user, reason=reason)
        except studio.WorkError as exc:
            raise ValueError(str(exc))
        return serialize.row(WorkTask.objects.get(pk=task.pk), TASK_FIELDS)

    @helpers.sync_tool(mcp)
    def log_time(task_id: int, minutes: int, note: str) -> dict:
        """Add time worked on a Task Centre task that its timer did not record, with what it was for."""
        from crm.modules.studio import services as studio
        user = context.current_user()
        task = studio.tasks_for(user).filter(pk=task_id).first()
        if task is None:
            raise ValueError('No such task, or you cannot see it.')
        try:
            t = studio.add_time(task, user, minutes, note)
        except studio.WorkError as exc:
            raise ValueError(str(exc))
        return {'ok': True, 'entry_id': t.pk, 'total_on_task': studio.time_on(task)['text']}

    @helpers.sync_tool(mcp)
    def list_tickets(status: str = '', limit: int = 50) -> list[dict]:
        """List support tickets, optionally filtered by status."""
        from crm.models import Ticket
        user = context.current_user()
        qs = permissions.scoped(Ticket.objects.all(), user, 'tickets', 'view')
        if status:
            qs = qs.filter(status=status)
        return serialize.rows(qs.order_by('-id'), TICKET_FIELDS, limit=limit)

    @helpers.sync_tool(mcp)
    def create_ticket(client_id: int, subject: str, description: str = '', priority: str = 'medium',
                      assignee_username: str = '', project_id: int = 0) -> dict:
        """Raise a support ticket for a client."""
        from crm.models import Client, Project
        user = context.current_user()
        permissions.require(user, 'tickets', 'create')
        client = helpers.get_scoped(user, Client, client_id, 'clients', 'view')
        assignee = get_user_model().objects.get(username=assignee_username) if assignee_username else None
        project = helpers.get_scoped(user, Project, project_id, 'projects', 'view') if project_id else None
        t = svc.create_ticket(user, client=client, subject=subject, description=description, priority=priority,
                              assignee=assignee, project=project)
        return serialize.row(t, TICKET_FIELDS)

    @helpers.sync_tool(mcp)
    def set_ticket_status(ticket_id: int, status: str, note: str = '') -> dict:
        """Update a support ticket's status (open/in_progress/waiting/resolved/closed)."""
        from crm.models import Ticket
        user = context.current_user()
        t = helpers.get_scoped(user, Ticket, ticket_id, 'tickets', 'edit')
        try:
            svc.set_ticket_status(t, user, status, note)
        except ValidationError as exc:
            raise ValueError(' '.join(exc.messages))
        t.refresh_from_db()
        return serialize.row(t, TICKET_FIELDS)
