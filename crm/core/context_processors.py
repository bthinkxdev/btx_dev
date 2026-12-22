"""Context for CRM pages only: navigation, notifications, company, test-mode banner."""
from __future__ import annotations


def crm(request):
    if not request.path.startswith('/crm/'):
        return {}
    from django.conf import settings
    ctx = {'crm_section': True, 'vapid_public_key': settings.VAPID_PUBLIC_KEY}
    user = getattr(request, 'user', None)
    try:
        from crm.models import CompanySettings
        company = CompanySettings.get()
    except Exception:  # pragma: no cover - before migrate
        return ctx
    ctx['company'] = company
    if user is None or not user.is_authenticated:
        return ctx
    from crm.models import Notification
    from . import nav
    match = getattr(request, 'resolver_match', None)
    url_name = match.url_name if match else ''
    ctx['nav_current'] = url_name
    from . import permissions
    ctx['can_new_task'] = not permissions.is_client(user) and permissions.has_perm(user, 'studio', 'create')
    unread = Notification.objects.filter(user=user, read_at__isnull=True)
    ctx['unread_count'] = unread.count()
    groups = nav.build_nav(user, url_name or '')
    if nav.uses_app_menu(user):
        tabs = nav.app_tabs(user, url_name or '', ctx['unread_count'])
        ctx['app_menu'] = nav.app_menu(user, url_name or '', groups, tabs)
        ctx['mobile_tabs'] = tabs
        ctx['nav_groups'] = nav.app_sidebar(user, url_name or '', ctx['app_menu'], tabs)
    else:
        ctx['nav_groups'] = groups
        ctx['mobile_tabs'] = nav.mobile_tabs(user, url_name or '')
    ctx['bar_tabs'] = nav.bar_tabs(user, url_name or '', ctx['unread_count'])
    ctx['is_tab_root'] = (url_name or '') in {t['name'] for t in ctx['bar_tabs']}
    ctx['quick_actions'] = nav.quick_actions(user)
    ctx['menu_groups'] = groups
    ctx['recent_notifications'] = list(unread.order_by('-id')[:8])
    try:
        from crm.modules.worktime import services as worktime
        ctx['work'] = worktime.widget(user)
        ctx['work_notice'] = worktime.notice_pending(user)
        ctx['work_notice_text'] = worktime.NOTICE_TEXT
        from crm.modules.performance import daily
        pending = daily.pending_for(user)
        if pending is not None:
            ctx['pending_report'], ctx['pending_report_token'] = pending, daily.token_for(pending)
    except Exception:  # never let the clock break a page
        ctx['work'] = None
    try:
        from crm.modules.closeday import services as closeday
        ctx['closeday_gate'] = company.closeday_mode != 'off' and closeday.applies_to(user)
    except Exception:
        ctx['closeday_gate'] = False
    ctx['gateway_test_mode'] = company.gateway_provider != 'none' and not company.gateway_live
    return ctx
