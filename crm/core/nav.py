"""Sidebar navigation. Items are hidden unless the user holds the permission (Part 2.2 'Hidden (permission)')."""
from __future__ import annotations

from django.urls import NoReverseMatch, reverse

from . import permissions

# (key, label, icon, [ (label, url_name, module, action[, minimum_scope]) ... ])
NAV = [
    ('MENU', [
        ('home', 'My Day', 'sun', [('My Day', 'crm:my_day', None, None)]),
        ('teamchat', 'Team Chat', 'chat', [('Team Chat', 'teamchat:chat_home', None, None)]),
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
            ('Team today', 'crm:team_today', 'attendance', 'view', 'team'),
            ('Sign-offs', 'crm:signoff_queue', 'attendance', 'view', 'team'),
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
            ('New task', 'crm:studio_new', 'studio', 'create'),
            ('All tasks', 'crm:studio_list', 'studio', 'view'),
            ('Task calendar', 'crm:studio_calendar', 'studio', 'view'),
            ('Overview', 'crm:studio_home', 'studio', 'view'),
            ('Team load', 'crm:studio_team', 'studio', 'assign'),
            ('Time on tasks', 'crm:studio_time', 'studio', 'view'),
            ('Request questions', 'crm:studio_brief_settings', 'studio', 'configure'),
            ('Escalations', 'crm:studio_escalations', 'studio', 'approve'),
            ('Ads', 'crm:studio_ads', 'studio', 'assign'),
            ('Client packages', 'crm:studio_packages', 'studio', 'configure'),
            ('Quality checks', 'crm:studio_qa_settings', 'studio', 'configure'),
        ]),
        ('deliverables', 'Deliverables', 'tasks', [
            ('Month checklist', 'crm:deliverable_checklist', 'deliverables', 'view'),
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
    ('Deliveries', 'crm:deliverable_checklist', 'deliverables', 'view', 'tasks'),
    ('Tasks', 'crm:studio_mine', 'studio', 'view', 'tasks'),
    ('Pipeline', 'crm:pipeline', 'deals', 'view', 'board'),
    ('Dashboard', 'crm:dashboard_finance', 'invoices', 'view', 'grid'),
    ('Projects', 'crm:project_list', 'projects', 'view', 'tasks'),
    ('Approvals', 'crm:approval_list', None, None, 'shield'),
]


# Four tabs plus Menu. Upload is the first, largest button on Home and is in the Menu.
CLIENT_TABS = [('Home', 'crm:studio_home', 'image'), ('My work', 'crm:studio_list', 'grid'), ('Account', 'crm:client_account', 'rupee'),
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
                kids.append({'label': clabel, 'href': href, 'name': url_name.split(':', 1)[1],
                             'active': current_url_name == url_name.split(':', 1)[1], 'badge': _nav_badge(url_name, user)})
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


# ------------------------------------------------------------------ the employee's menu
# Staff who do the daily work use the app from a phone. They get the same pages as before, arranged by how often they need them:
# four tabs at the bottom, the next most used as big buttons under More, and everything else folded inside a named drawer.
# Owners, HR, supervisors and the other office roles keep the full sidebar above.

EMPLOYEE_ROLES = ('sales_executive', 'sales_manager', 'telecaller', 'team_member', 'image_editor', 'creative_specialist', 'ads_expert')
FULL_MENU_ROLES = ('owner', 'finance_executive', 'accountant', 'hr_manager', 'auditor', 'business_manager', 'project_manager', 'studio_supervisor')

APP_TABS = [  # (label, url name, module, action, icon): the first four this person may open
    ('My Day', 'my_day', None, None, 'sun'),
    ('Leads', 'lead_list', 'leads', 'view', 'users'),
    ('Follow-ups', 'followup_calendar', 'leads', 'view', 'calendar'),
    ('Tasks', 'studio_mine', 'studio', 'view', 'tasks'),
    ('My hours', 'my_time', None, None, 'clock'),
    ('Alerts', 'notification_list', None, None, 'bell'),
]

APP_DASHBOARDS = ('dashboard_sales', 'dashboard_studio', 'dashboard_delivery')     # the first one they have is "Dashboard"
APP_WORK = [('chat_home', 'Team Chat', 'chat'), ('client_list', 'Clients', 'briefcase'), ('quotation_list', 'Quotations', 'document'), ('studio_new', 'New task', 'plus')]
APP_TEAM = [('team_today', 'Team today', 'eye'), ('signoff_queue', 'Sign-offs', 'check'), ('team_time', 'Team hours', 'clock'),
            ('performance_board', 'Performance', 'trophy'), ('daily_board', 'Daily reports', 'note')]
APP_ME = [('my_time', 'My hours', 'clock'), ('leave_list', 'Leave', 'leave'), ('expense_list', 'Expenses', 'receipt'), ('my_payslips', 'Payslips', 'payroll')]
APP_DRAWERS = [  # (key, label, icon, url names in the order they are used)
    ('leadtools', 'Lead tools', 'funnel', ('lead_import', 'inbox_list', 'stale_leads', 'duplicate_list', 'lost_analysis', 'source_list',
                                           'chat_list', 'webinar_list', 'webinar_registrations')),
    ('salestools', 'Sales tools', 'board', ('pipeline', 'targets', 'service_list')),
    ('tasktools', 'Task tools', 'tasks', ('studio_list', 'studio_calendar', 'studio_home', 'studio_team', 'studio_escalations', 'studio_ads', 'studio_packages',
                                          'studio_brief_settings', 'studio_qa_settings', 'deliverable_checklist', 'deliverable_mine', 'deliverable_list', 'deliverable_workload')),
    ('projects', 'Projects and support', 'folder', ('project_list', 'task_list', 'timesheet', 'timesheet_approvals', 'blockers', 'ticket_list')),
    ('reports', 'Reports', 'chart', ('dashboard_sales', 'dashboard_studio', 'dashboard_delivery', 'report_index', 'ai_analyst')),
]
APP_LABELS = {'dashboard_sales': 'Sales dashboard', 'dashboard_studio': 'Task dashboard', 'dashboard_delivery': 'Delivery dashboard',
              'studio_home': 'Task overview', 'studio_team': 'Task team load', 'deliverable_workload': 'Deliverables team load', 'deliverable_checklist': 'Month checklist',
              'deliverable_list': 'Deliverables team board'}


def uses_app_menu(user) -> bool:
    if permissions.is_client(user) or permissions.is_super_admin(user):
        return False
    return bool(permissions.has_role(user, *EMPLOYEE_ROLES) and not permissions.has_role(user, *FULL_MENU_ROLES))


def app_tabs(user, current_url_name: str, unread: int = 0) -> list:
    tabs = []
    for label, name, module, action, icon in APP_TABS:
        if module and not permissions.has_perm(user, module, action):
            continue
        stem = name.rsplit('_', 1)[0]
        badge = unread if name == 'notification_list' else _nav_badge(f'crm:{name}', user)
        tabs.append({'label': label, 'name': name, 'href': reverse(f'crm:{name}'), 'icon': icon, 'badge': badge,
                     'active': bool(current_url_name) and (current_url_name == name or (stem in ('lead', 'studio') and current_url_name.startswith(stem + '_')))})
        if len(tabs) == 4:
            break
    return tabs


def app_menu(user, current_url_name: str, groups: list, tabs: list) -> dict:
    """The person's pages in priority order. Built from the same permission-checked links as the full sidebar, so it can
    add nothing they may not open, and anything not given a place below still appears, under Other."""
    links = {k['name']: k for g in groups for i in g['items'] for k in i['children']}
    for name, label, allowed in (('leave_list', 'Leave', permissions.has_perm(user, 'leave', 'view')), ('my_payslips', 'Payslips', True)):
        if allowed and name not in links:
            links[name] = {'label': label, 'href': reverse(f'crm:{name}'), 'name': name, 'active': current_url_name == name, 'badge': 0}
    placed = {t['name'] for t in tabs} | {'my_day', 'approval_list'}

    def take(name, label=None, icon=None):
        placed.add(name)
        return {**links[name], 'label': label or APP_LABELS.get(name, links[name]['label']), 'icon': icon}

    work = []
    dash = next((n for n in APP_DASHBOARDS if n in links), None)
    if dash:
        work.append(take(dash, 'Dashboard', 'grid'))
    work += [take(n, l, i) for n, l, i in APP_WORK if n in links]
    sections = [{'label': 'Work', 'items': work}] if work else []
    team = [take(n, l, i) for n, l, i in APP_TEAM if n in links]
    if team:
        sections.append({'label': 'My team', 'items': team})
    sections.append({'label': 'Me', 'items': [take(n, l, i) for n, l, i in APP_ME if n in links]})
    drawers = []
    for key, label, icon, names in APP_DRAWERS:
        inside = [take(n) for n in names if n in links and n not in placed]
        if inside:
            drawers.append({'key': key, 'label': label, 'icon': icon, 'items': inside})
    rest = [take(n) for n in list(links) if n not in placed]
    if rest:
        drawers.append({'key': 'other', 'label': 'Other', 'icon': 'grid', 'items': rest})
    return {'sections': sections, 'drawers': drawers, 'approvals': links.get('approval_list')}


def app_sidebar(user, current_url_name: str, menu: dict, tabs: list) -> list:
    """The same arrangement for the sidebar, when an employee opens the app on a computer."""
    def single(link, icon):
        return {'key': link['name'], 'label': link['label'], 'icon': icon, 'children': [link], 'single': True, 'active': link['active']}

    first = [single(t, t['icon']) for t in tabs]
    if not any(t['name'] == 'my_day' for t in tabs):
        first.insert(0, single({'label': 'My Day', 'name': 'my_day', 'href': reverse('crm:my_day'), 'active': current_url_name == 'my_day', 'badge': 0}, 'sun'))
    groups = []
    for n, section in enumerate(menu['sections']):
        items = [single(i, i['icon']) for i in section['items'] if not any(t['name'] == i['name'] for t in tabs)]
        if n == 0 and section['label'] == 'Work':
            items = first + items
            first = []
        if items:
            groups.append({'label': 'MENU' if section['label'] == 'Work' else section['label'].upper(), 'items': items})
    if first:
        groups.insert(0, {'label': 'MENU', 'items': first})
    more = [{'key': d['key'], 'label': d['label'], 'icon': d['icon'], 'children': d['items'], 'single': False,
             'active': any(i['active'] for i in d['items'])} for d in menu['drawers']]
    if menu['approvals']:
        more.append(single(menu['approvals'], 'shield'))
    if more:
        groups.append({'label': 'MORE', 'items': more})
    return groups


def _client_nav(current_url_name: str) -> list:
    """A customer's menu: their work, their account and nothing else."""
    kids = []
    for label, url_name in (('Home', 'crm:studio_home'), ('My work', 'crm:studio_list'), ('My submissions', 'crm:studio_requirements'),
                            ('New request', 'crm:studio_new'), ('Upload photos', 'crm:studio_upload'), ('My account', 'crm:client_account'),
                            ('Notifications', 'crm:notification_list'), ('My profile', 'crm:profile')):
        name = url_name.split(':', 1)[1]
        kids.append({'label': label, 'href': reverse(url_name), 'active': current_url_name == name, 'badge': 0})
    return [{'label': 'MENU', 'items': [{'key': 'photos', 'label': 'My work', 'icon': 'image', 'children': kids, 'single': False,
                                          'active': True}]}]


def _nav_badge(url_name: str, user) -> int:
    """Count shown beside a sidebar entry: tasks given to this person that they have not opened, and job applications waiting for HR."""
    if url_name == 'crm:studio_mine':
        from crm.modules.studio.services import unseen_count
        return unseen_count(user)
    if url_name == 'teamchat:chat_home':
        from teamchat.services import badge_count
        return badge_count(user)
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


# ------------------------------------------------------------------ the app tab bar (every role)
# Five places that never move: Today first, the person's most used page, Team Chat, Inbox, then Menu. Phones show them
# along the bottom, tablets down the left edge; computers keep the sidebar.

SHORTCUTS = {  # (label, url name, module, action, icon)
    'leads': ('Leads', 'lead_list', 'leads', 'view', 'users'),
    'followups': ('Follow-ups', 'followup_calendar', 'leads', 'view', 'calendar'),
    'tasks': ('Tasks', 'studio_mine', 'studio', 'view', 'tasks'),
    'hours': ('My hours', 'my_time', None, None, 'clock'),
    'projects': ('Projects', 'project_list', 'projects', 'view', 'folder'),
    'invoices': ('Invoices', 'invoice_list', 'invoices', 'view', 'invoice'),
    'payments': ('Payments', 'payment_list', 'payments', 'view', 'rupee'),
    'attendance': ('Attendance', 'attendance', 'attendance', 'view', 'clock'),
    'leave': ('Leave', 'leave_list', 'leave', 'view', 'leave'),
    'owner': ('Dashboard', 'dashboard_owner', 'reports', 'view', 'chart'),
    'pipeline': ('Pipeline', 'pipeline', 'deals', 'view', 'board'),
    'clients': ('Clients', 'client_list', 'clients', 'view', 'briefcase'),
}
SHORTCUT_ORDER = [  # first matching role wins; then the two first shortcuts this person may open
    (('owner', 'business_manager'), ('owner', 'leads', 'tasks')),
    (('finance_executive', 'accountant', 'auditor'), ('invoices', 'payments')),
    (('hr_manager',), ('attendance', 'leave')),
    (('project_manager',), ('projects', 'tasks')),
    (('studio_supervisor',), ('tasks', 'projects')),
    (('sales_executive', 'sales_manager', 'telecaller'), ('leads', 'followups')),
    (('team_member', 'image_editor', 'creative_specialist', 'ads_expert'), ('tasks', 'hours')),
]
SHORTCUT_FALLBACK = ('leads', 'followups', 'tasks', 'projects', 'clients', 'hours')


def _shortcut_allowed(user, key) -> bool:
    label, name, module, action, icon = SHORTCUTS[key]
    if module and not permissions.has_perm(user, module, action):
        return False
    if name == 'dashboard_owner':
        try:
            from crm.modules.reports import dashboards
            return bool(dashboards.can_open(user, 'owner'))
        except Exception:
            return False
    return True


def bar_tabs(user, current_url_name: str, unread: int = 0) -> list:
    """Today, two shortcuts, Inbox. The Menu button is drawn by the template."""
    current = current_url_name or ''
    if permissions.is_client(user):
        return [{**t, 'name': '', 'badge': unread if t['icon'] == 'bell' else 0} for t in _client_tabs(current)]
    wanted = []
    if permissions.is_super_admin(user):
        wanted += ['owner', 'leads', 'tasks']
    for roles, keys in SHORTCUT_ORDER:
        if permissions.has_role(user, *roles):
            wanted += list(keys)
    wanted += list(SHORTCUT_FALLBACK)
    from teamchat.services import badge_count, is_chat_user
    chat = is_chat_user(user)
    picked = []
    for key in wanted:
        if key not in picked and _shortcut_allowed(user, key):
            picked.append(key)
        if len(picked) == (1 if chat else 2):      # Team Chat takes the second shortcut's place
            break
    tabs = [{'label': 'Today', 'name': 'my_day', 'href': reverse('crm:my_day'), 'icon': 'home', 'badge': 0, 'active': current == 'my_day'}]
    for key in picked:
        label, name, module, action, icon = SHORTCUTS[key]
        try:
            href = reverse(f'crm:{name}')
        except NoReverseMatch:
            continue
        stem = name.rsplit('_', 1)[0]
        active = current == name or (stem in ('lead', 'studio', 'project', 'invoice', 'payment', 'leave') and current.startswith(stem + '_'))
        tabs.append({'label': label, 'name': name, 'href': href, 'icon': icon, 'badge': _nav_badge(f'crm:{name}', user), 'active': active})
    if chat:
        tabs.append({'label': 'Chat', 'name': 'chat_home', 'href': reverse('teamchat:chat_home'), 'icon': 'chat',
                     'badge': badge_count(user), 'active': current.startswith('chat_')})
    tabs.append({'label': 'Inbox', 'name': 'my_inbox', 'href': reverse('crm:my_inbox'), 'icon': 'inbox', 'badge': unread,
                 'active': current in ('my_inbox', 'notification_list', 'approval_list', 'approval_detail')})
    return tabs


def quick_actions(user) -> list:
    """The "Create" row at the top of the menu: what this person can start from anywhere."""
    out = []
    for label, name, module, icon in (('New lead', 'lead_create', 'leads', 'users'), ('New task', 'studio_new', 'studio', 'tasks'),
                                      ('Expense', 'expense_create', 'expenses', 'receipt'), ('Payment', 'payment_record', 'payments', 'rupee')):
        if permissions.has_perm(user, module, 'create'):
            try:
                out.append({'label': label, 'href': reverse(f'crm:{name}'), 'icon': icon})
            except NoReverseMatch:
                continue
    return out


# ------------------------------------------------------------------ "up": the page this one belongs to
# Back (history) returns to wherever the person came from. Up always leads to the page above this one, so a page opened
# from a notification, a shared link or a fresh app window still has a way out. Most parents follow from the URL names
# (invoice_edit -> invoice_detail -> invoice_list). A list page is only offered when it is in the person's own menu, which
# is permission-checked, so Up never leads to "not allowed".
UP_PARENTS = {  # pages the names cannot place: parents to try, nearest first
    'studio_detail': ('studio_list', 'studio_mine'),
    'studio_requirement': ('studio_requirements',),
    'signoff_detail': ('signoff_queue',),
    'team_report': ('team_today',),
    'person_time': ('team_time',),
    'staff_profile': ('performance_board',),
    'daily_report': ('daily_board',),
    'deliverable_detail': ('deliverable_list', 'deliverable_checklist', 'deliverable_mine'),
    'webinar_lead_detail': ('webinar_registrations',),
    'event_detail': ('gateway_events',),
    'allocate_payment': ('payment_detail',),
    'campaign_edit': ('source_list',),
    'contact_add': ('client_detail',),
    'contact_edit': ('client_detail',),
    'studio_image': ('studio_detail',),
    'studio_client_logins': ('client_detail',),
    'desk_goals': ('desk_home',),
    'desk_plan': ('desk_home',),
    'bee_chat': ('bee_chats', 'desk_home'),
    'client_invoice': ('client_account',),
}


def up_link(context) -> dict | None:
    """{'href', 'label'} of the parent page, or None on a top-level page."""
    request = context.get('request')
    match = getattr(request, 'resolver_match', None)
    if match is None or not match.url_name or match.namespace not in ('crm', 'teamchat'):
        return None
    name, kwargs, ns = match.url_name, match.kwargs, match.namespace
    menu = {k['href']: k['label'] for g in context.get('menu_groups') or () for i in g['items'] for k in i['children']}
    for tab in context.get('bar_tabs') or ():
        menu.setdefault(tab['href'], tab['label'])
    if request.path in menu or name in ('home', 'my_day'):
        return None
    for parent, with_args in _up_candidates(name, kwargs):
        if with_args:
            # The record this page is about (a task's image -> that task), else the record whose address this one extends.
            obj = _page_object(context, parent)
            href = _reverse(f'{ns}:{parent}', {'pk': obj.pk}) if obj else _reverse(f'{ns}:{parent}', kwargs)
            if href and href != request.path and (obj or request.path.startswith(href)):
                return {'href': href, 'label': str(obj) if obj else _model_for(parent).capitalize()}
            continue
        href = _reverse(f'{ns}:{parent}', None)
        if href and href != request.path and href in menu:
            return {'href': href, 'label': menu[href]}
    for item in (i for g in context.get('menu_groups') or () for i in g['items']):
        if item.get('active') and item['children'][0]['href'] != request.path:
            return {'href': item['children'][0]['href'], 'label': item['children'][0]['label']}
    return None


def _up_candidates(name: str, kwargs: dict):
    """Parents to try, nearest first: (url name, reverse with this page's arguments?)."""
    if name in UP_PARENTS:
        for parent in UP_PARENTS[name]:
            if kwargs:
                yield parent, True
            yield parent, False
        return
    parts = name.split('_')
    for cut in range(len(parts) - 1, 0, -1):
        stem = '_'.join(parts[:cut])
        if kwargs:
            yield f'{stem}_detail', True
        for parent in (f'{stem}_list', f'{stem}s', f'{stem}_home', stem):
            yield parent, False


def _reverse(name: str, kwargs: dict | None) -> str:
    """The parent's address, given this page's arguments; a record parent needs only the record's own pk."""
    for args in ([kwargs, {'pk': kwargs['pk']}] if kwargs and 'pk' in kwargs and len(kwargs) > 1 else [kwargs]):
        try:
            return reverse(name, kwargs=args)
        except NoReverseMatch:
            continue
    return ''


UP_MODELS = {'studio': 'worktask', 'career_application': 'jobapplication', 'signoff': 'daysignoff'}   # url stem -> model, where they differ


def _model_for(parent: str) -> str:
    stem = parent.rsplit('_', 1)[0]
    return UP_MODELS.get(stem, stem.replace('_', ''))


def _page_object(context, parent: str):
    """The record of the parent's kind that this page shows (its own object, or the one it belongs to)."""
    from django.db.models import Model
    model_name = _model_for(parent)
    values = [v for d in context.dicts for v in d.values()] + [getattr(context.get('form'), 'instance', None)]
    return next((v for v in values if isinstance(v, Model) and v.pk and v._meta.model_name == model_name), None)
