"""Sidebar navigation. Items are hidden unless the user holds the permission (Part 2.2 'Hidden (permission)')."""
from __future__ import annotations

from django.urls import NoReverseMatch, reverse

from . import permissions

# (key, label, icon, [ (label, url_name, module, action[, minimum_scope]) ... ])
NAV = [
    ('MENU', [
        ('home', 'My Day', 'sun', [('My Day', 'crm:my_day', None, None)]),
        ('dashboards', 'Dashboards', 'grid', [
            ('Owner', 'crm:dashboard_owner', 'reports', 'view', 'company'),
            ('Sales', 'crm:dashboard_sales', 'leads', 'view'),
            ('Finance', 'crm:dashboard_finance', 'invoices', 'view', 'company'),
            ('Delivery', 'crm:dashboard_delivery', 'projects', 'view'),
            ('Task Centre', 'crm:dashboard_studio', 'studio', 'view'),
            ('HR', 'crm:hr_dashboard', 'employees', 'view', 'company'),
        ]),
        ('mytime', 'Working time', 'clock', [
            ('My time', 'crm:my_time', None, None),
            ('Team time', 'crm:team_time', 'attendance', 'view', 'team'),
            ('Live board', 'crm:live_board', 'attendance', 'view', 'team'),
        ]),
        ('performance', 'Team performance', 'chart', [
            ('Team performance', 'crm:performance_board', 'attendance', 'view', 'team'),
            ('Daily reports', 'crm:daily_board', 'attendance', 'view', 'team'),
        ]),
        ('approvals', 'Approvals', 'shield', [('Approvals', 'crm:approval_list', None, None)]),
        ('myexp', 'My expenses', 'receipt', [('My expenses', 'crm:expense_list', 'expenses', 'view')]),
    ]),
    ('SALES', [
        ('leads', 'Leads', 'users', [
            ('All leads', 'crm:lead_list', 'leads', 'view'),
            ('Follow-up calendar', 'crm:followup_calendar', 'leads', 'view'),
            ('Import leads', 'crm:lead_import', 'leads', 'import'),
            ('Inbound inbox', 'crm:inbox_list', 'leads', 'assign'),
            ('Duplicates', 'crm:duplicate_list', 'leads', 'assign'),
            ('Stale and unassigned', 'crm:stale_leads', 'leads', 'assign'),
            ('Lost-lead analysis', 'crm:lost_analysis', 'leads', 'view'),
            ('Sources and campaigns', 'crm:source_list', 'leads', 'configure'),
            ('Website chats', 'crm:chat_list', 'chats', 'view'),
            ('Webinars', 'crm:webinar_list', 'leads', 'view'),
            ('Webinar registrations', 'crm:webinar_registrations', 'leads', 'view'),
        ]),
        ('pipeline', 'Pipeline', 'board', [
            ('Pipeline board', 'crm:pipeline', 'deals', 'view'),
            ('Targets and performance', 'crm:targets', 'deals', 'view'),
        ]),
        ('quotations', 'Quotations', 'document', [('Quotations', 'crm:quotation_list', 'quotations', 'view')]),
        ('clients', 'Clients', 'briefcase', [
            ('Client directory', 'crm:client_list', 'clients', 'view'),
            ('Service catalogue', 'crm:service_list', 'services', 'view'),
        ]),
        ('studio', 'Task Centre', 'tasks', [
            ('My tasks', 'crm:studio_mine', 'studio', 'view'),
            ('Overview', 'crm:studio_home', 'studio', 'view'),
            ('New task', 'crm:studio_new', 'studio', 'create'),
            ('All tasks', 'crm:studio_list', 'studio', 'view'),
            ('Submissions', 'crm:studio_requirements', 'studio', 'view'),
            ('Upload photos', 'crm:studio_upload', 'studio', 'create'),
            ('Team load', 'crm:studio_team', 'studio', 'assign'),
            ('Request questions', 'crm:studio_brief_settings', 'studio', 'configure'),
            ('Escalations', 'crm:studio_escalations', 'studio', 'approve'),
            ('Ads', 'crm:studio_ads', 'studio', 'assign'),
            ('Client packages', 'crm:studio_packages', 'studio', 'configure'),
            ('Quality checks', 'crm:studio_qa_settings', 'studio', 'configure'),
        ]),
        ('deliverables', 'Deliverables', 'tasks', [
            ('My deliverables', 'crm:deliverable_mine', 'deliverables', 'view'),
            ('Team board', 'crm:deliverable_list', 'deliverables', 'assign'),
            ('Team load', 'crm:deliverable_workload', 'deliverables', 'assign'),
        ]),
    ]),
    ('MONEY', [
        ('collections', 'Collections', 'link', [
            ('Payment links', 'crm:link_list', 'payment_links', 'view'),
            ('Payments', 'crm:payment_list', 'payments', 'view'),
            ('Verify manual payments', 'crm:payment_verify_queue', 'payments', 'approve'),
            ('Allocation', 'crm:allocation', 'payments', 'create'),
            ('Refunds', 'crm:refund_list', 'refunds', 'view'),
            ('Gateway events', 'crm:gateway_events', 'payments', 'approve'),
        ]),
        ('billing', 'Invoices', 'invoice', [
            ('Invoices', 'crm:invoice_list', 'invoices', 'view'),
            ('Credit notes', 'crm:credit_note_list', 'invoices', 'view'),
            ('Receivables ageing', 'crm:receivables', 'invoices', 'view'),
            ('Customer advances', 'crm:advances', 'payments', 'view'),
            ('TDS receivable', 'crm:tds_receivable', 'payments', 'view'),
        ]),
        ('expenses', 'Expenses', 'receipt', [
            ('Expenses and bills', 'crm:expense_list', 'expenses', 'view'),
            ('Approval queue', 'crm:expense_approvals', 'expenses', 'approve'),
            ('Vendors', 'crm:vendor_list', 'vendors', 'view'),
            ('Recurring expenses', 'crm:recurring_expense_list', 'expenses', 'approve'),
            ('TDS payable', 'crm:tds_payable', 'expenses', 'approve'),
        ]),
        ('accounting', 'Accounting', 'book', [
            ('Accounting dashboard', 'crm:accounting_dashboard', 'accounting', 'view'),
            ('Chart of accounts', 'crm:account_list', 'accounting', 'view'),
            ('Journal entries', 'crm:journal_list', 'accounting', 'view'),
            ('General ledger', 'crm:general_ledger', 'accounting', 'view'),
            ('Trial balance', 'crm:trial_balance', 'accounting', 'view'),
            ('Profit and loss', 'crm:profit_loss', 'accounting', 'view'),
            ('Balance sheet', 'crm:balance_sheet', 'accounting', 'view'),
            ('Cash flow', 'crm:cash_flow', 'accounting', 'view'),
            ('GST and TDS reports', 'crm:tax_reports', 'accounting', 'view'),
            ('Periods', 'crm:period_list', 'accounting', 'view'),
        ]),
        ('banking', 'Banking', 'bank', [
            ('Bank accounts', 'crm:bank_account_list', 'banking', 'view'),
            ('Reconciliation', 'crm:reconciliation', 'banking', 'view'),
            ('Settlements', 'crm:settlement_list', 'banking', 'view'),
        ]),
    ]),
    ('DELIVERY', [
        ('contracts', 'Contracts', 'folder', [
            ('Contracts', 'crm:contract_list', 'contracts', 'view'),
            ('Renewals', 'crm:renewals', 'contracts', 'view'),
            ('Recurring billing', 'crm:billing_schedule', 'contracts', 'view'),
            ('Exceptions to fix', 'crm:exception_list', 'contracts', 'view'),
        ]),
        ('projects', 'Projects', 'tasks', [
            ('Project portfolio', 'crm:project_list', 'projects', 'view'),
            ('Project tasks', 'crm:task_list', 'tasks', 'view'),
            ('Timesheets', 'crm:timesheet', 'tasks', 'view'),
            ('Timesheet approvals', 'crm:timesheet_approvals', 'tasks', 'approve'),
            ('Blockers and overdue', 'crm:blockers', 'tasks', 'view'),
        ]),
        ('tickets', 'Support tickets', 'ticket', [('Tickets', 'crm:ticket_list', 'tickets', 'view')]),
    ]),
    ('PEOPLE', [
        ('hr', 'HR', 'id', [
            ('Employees', 'crm:employee_list', 'employees', 'view', 'company'),
            ('Attendance', 'crm:attendance', 'attendance', 'view', 'company'),
            ('Attendance fines', 'crm:fines', 'attendance', 'edit', 'company'),
            ('Leave', 'crm:leave_list', 'leave', 'view', 'company'),
            ('Holidays and shifts', 'crm:holiday_list', 'leave', 'configure', 'company'),
            ('HR approvals', 'crm:hr_approvals', 'leave', 'approve', 'company'),
            ('Job openings', 'crm:career_list', 'employees', 'view', 'company'),
            ('Job applications', 'crm:career_applications', 'employees', 'view', 'company'),
            ('Interviews', 'crm:career_interviews', 'employees', 'view', 'company'),
        ]),
        ('payroll', 'Payroll', 'payroll', [
            ('Payroll runs', 'crm:payroll_list', 'payroll', 'view'),
            ('Salary structures', 'crm:salary_structures', 'payroll', 'edit'),
            ('Commissions', 'crm:commission_list', 'commissions', 'view'),
            ('My payslips', 'crm:my_payslips', '', ''),
        ]),
    ]),
    ('INSIGHTS', [
        ('reports', 'Reports', 'chart', [
            ('Report catalogue', 'crm:report_index', 'reports', 'view'),
            ('AI sales analyst', 'crm:ai_analyst', 'ai_analyst', 'view'),
        ]),
        ('admin', 'Administration', 'settings', [
            ('Company settings', 'crm:settings_company', 'settings', 'configure'),
            ('Our works', 'crm:work_list', 'settings', 'configure'),
            ('Users and roles', 'crm:user_list', 'settings', 'configure'),
            ('Permission matrix', 'crm:role_list', 'settings', 'configure'),
            ('Teams and departments', 'crm:team_list', 'settings', 'configure'),
            ('Approval and SLA policy', 'crm:settings_policy', 'settings', 'configure'),
            ('Tax and numbering', 'crm:settings_tax', 'settings', 'configure'),
            ('Payment gateway', 'crm:settings_gateway', 'settings', 'configure'),
            ('Message templates', 'crm:template_list', 'settings', 'configure'),
            ('Jobs and health', 'crm:job_list', 'automation', 'view'),
            ('Audit log', 'crm:audit_log', 'audit', 'view'),
            ('Security events', 'crm:security_events', 'audit', 'view'),
        ]),
    ]),
]


# Phone bottom bar: (label, url_name, module, action, icon). First three the user may open, then "More".
MOBILE_TABS = [
    ('My Day', 'crm:my_day', None, None, 'sun'),
    ('Leads', 'crm:lead_list', 'leads', 'view', 'users'),
    ('Follow-ups', 'crm:followup_calendar', 'leads', 'view', 'calendar'),
    ('Deliveries', 'crm:deliverable_mine', 'deliverables', 'view', 'tasks'),
    ('Tasks', 'crm:studio_mine', 'studio', 'view', 'tasks'),
    ('Pipeline', 'crm:pipeline', 'deals', 'view', 'board'),
    ('Dashboard', 'crm:dashboard_finance', 'invoices', 'view', 'grid'),
    ('Projects', 'crm:project_list', 'projects', 'view', 'tasks'),
    ('Project tasks', 'crm:task_list', 'tasks', 'view', 'tasks'),
    ('Approvals', 'crm:approval_list', None, None, 'shield'),
]


CLIENT_TABS = [('Home', 'crm:studio_home', 'image'), ('My work', 'crm:studio_list', 'grid'), ('Upload', 'crm:studio_upload', 'plus'),
               ('Alerts', 'crm:notification_list', 'bell')]


def _client_tabs(current_url_name: str) -> list:
    tabs = []
    for label, url_name, icon in CLIENT_TABS:
        name = url_name.split(':', 1)[1]
        tabs.append({'label': label, 'href': reverse(url_name), 'icon': icon,
                     'active': current_url_name == name or (name == 'studio_list' and current_url_name in ('studio_detail', 'studio_requirement', 'studio_requirements'))})
    return tabs


def mobile_tabs(user, current_url_name: str, limit: int = 5) -> list:
    if permissions.is_client(user):
        return _client_tabs(current_url_name)
    tabs = []
    for label, url_name, module, action, icon in MOBILE_TABS:
        if module and not permissions.has_perm(user, module, action):
            continue
        if url_name == 'crm:dashboard_finance':
            from crm.modules.reports import dashboards
            if not dashboards.can_open(user, 'finance'):
                continue
        try:
            href = reverse(url_name)
        except NoReverseMatch:
            continue
        stem = url_name.split(':', 1)[1].rsplit('_', 1)[0]
        tabs.append({'label': label, 'href': href, 'icon': icon,
                     'active': bool(current_url_name) and (current_url_name == url_name.split(':', 1)[1]
                                                           or current_url_name.startswith(stem + '_'))})
        if len(tabs) == limit:
            break
    return tabs


# Sidebar sections by team. The Money section is for the finance team only; everyone else files their own
# expense claims through the "My expenses" shortcut. Sales users also never see People or Delivery.
FINANCE_ROLES = ('finance_executive', 'accountant', 'auditor', 'business_manager')
SALES_ROLES = ('sales_executive', 'sales_manager', 'telecaller')
SALES_HIDDEN_GROUPS = {'PEOPLE', 'DELIVERY'}
OVERRIDING_ROLES = ('owner', 'finance_executive', 'accountant', 'hr_manager', 'auditor', 'business_manager', 'project_manager')


def is_finance_team(user) -> bool:
    return bool(permissions.is_super_admin(user) or permissions.has_role(user, *FINANCE_ROLES))


def is_sales_only(user) -> bool:
    """Sales executives, managers and telecallers who hold no other role that needs People or Delivery."""
    return bool(permissions.has_role(user, *SALES_ROLES)
                and not permissions.is_super_admin(user) and not permissions.has_role(user, *OVERRIDING_ROLES))


def build_nav(user, current_url_name: str) -> list:
    if permissions.is_client(user):
        return _client_nav(current_url_name)
    groups = []
    finance = is_finance_team(user)
    hide = set(SALES_HIDDEN_GROUPS) if is_sales_only(user) else set()
    if not finance:
        hide.add('MONEY')
    for group_label, items in NAV:
        if group_label in hide:
            continue
        visible_items = []
        for key, label, icon, children in items:
            if key == 'myexp' and finance:
                continue   # the finance team has the full Expenses section under Money
            kids = []
            for clabel, url_name, module, action, *rest in children:
                if module and not permissions.has_perm(user, module, action):
                    continue
                if rest and not permissions.has_scope(user, module, action, rest[0]):
                    continue
                try:
                    href = reverse(url_name)
                except NoReverseMatch:
                    continue
                kids.append({'label': clabel, 'href': href, 'active': current_url_name == url_name.split(':', 1)[1],
                             'badge': _nav_badge(url_name, user)})
            if not kids:
                continue
            prefixes = {c[1].split(':', 1)[1].rsplit('_', 1)[0] + '_' for c in children}
            family = bool(current_url_name) and any(current_url_name.startswith(p) for p in prefixes)
            visible_items.append({'key': key, 'label': label, 'icon': icon, 'children': kids,
                                  'single': len(children) == 1,
                                  'active': any(k['active'] for k in kids) or family})
        if group_label == 'INSIGHTS' and permissions.is_super_admin(user):
            visible_items.append(_lead_finder_item(current_url_name))
        if visible_items:
            groups.append({'label': group_label, 'items': visible_items})
    return groups


def _client_nav(current_url_name: str) -> list:
    """A customer's menu: their photos and nothing else."""
    kids = []
    for label, url_name in (('Home', 'crm:studio_home'), ('My work', 'crm:studio_list'), ('My submissions', 'crm:studio_requirements'),
                            ('New request', 'crm:studio_new'), ('Upload photos', 'crm:studio_upload'), ('Notifications', 'crm:notification_list'), ('My profile', 'crm:profile')):
        name = url_name.split(':', 1)[1]
        kids.append({'label': label, 'href': reverse(url_name), 'active': current_url_name == name, 'badge': 0})
    return [{'label': 'MENU', 'items': [{'key': 'photos', 'label': 'My work', 'icon': 'image', 'children': kids, 'single': False,
                                          'active': True}]}]


def _nav_badge(url_name: str, user) -> int:
    """Count shown beside a sidebar entry: tasks given to this person that they have not opened, and job applications waiting for HR."""
    if url_name == 'crm:studio_mine':
        from crm.modules.studio.services import unseen_count
        return unseen_count(user)
    if url_name != 'crm:career_applications':
        return 0
    try:
        from pages.models import JobApplication
        return JobApplication.objects.filter(status=JobApplication.STATUS_NEW).count()
    except Exception:
        return 0


def _lead_finder_item(current_url_name: str) -> dict:
    """Admin-only entry for the standalone leadfinder app (its url names all start with lf_)."""
    kids = [{'label': 'Lead Finder', 'href': reverse('leadfinder:lf_index'), 'active': current_url_name == 'lf_index'},
            {'label': 'Search history', 'href': reverse('leadfinder:lf_history'), 'active': current_url_name == 'lf_history'}]
    return {'key': 'leadfinder', 'label': 'Lead Finder', 'icon': 'search', 'children': kids, 'single': False,
            'active': (current_url_name or '').startswith('lf_')}
