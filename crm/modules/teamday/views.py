"""Team today: the operations manager's checklist with live figures, everyone's day at a glance, and the combined report to the CEO."""
from __future__ import annotations

from datetime import date

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from crm.core import permissions
from crm.core.views import staff_required
from crm.models import TeamDayReport
from crm.modules.signoff import services as signoff
from crm.modules.worktime import services as wt
from crm.modules.worktime.views import MODULE, can_see_team, visible_users

from . import services as svc
from .figures import Figures


def _guard(request):
    if not can_see_team(request.user):
        permissions.denied(request.user, MODULE, 'view', request)


def _day(raw: str | None, today: date) -> date:
    """A day from the address, never in the future."""
    try:
        d = date.fromisoformat(raw) if raw else today
    except ValueError:
        return today
    return min(d, today)


def _people(user) -> list:
    return [u for u in visible_users(user) if wt.tracked(u) and u.pk != user.pk]


@staff_required
@never_cache
def team_today(request):
    _guard(request)
    today = wt.local_day()
    day = _day(request.GET.get('day'), today)
    people = _people(request.user)
    departments = svc.departments(people)
    figures = Figures(day, people, departments).all()
    rows = svc.person_rows(day, people)
    return render(request, 'crm/teamday/today.html', {
        'day': day, 'today': today, 'is_today': day == today, 'sections': svc.checklist(request.user, day, figures),
        'groups': svc.group(rows), 'waiting': signoff.waiting_for(request.user), 'report': svc.report_for(day),
    })


@staff_required
@require_POST
def team_tick(request):
    _guard(request)
    today = wt.local_day()
    day = _day(request.POST.get('day'), today)
    if day != today:
        return JsonResponse({'ok': False, 'error': 'Only today can be ticked.'}, status=400)
    try:
        svc.tick(request.user, day, request.POST.get('item', ''), request.POST.get('on') == '1')
    except svc.ReportError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    at = svc.ticks(request.user, day).get(request.POST.get('item', ''))
    return JsonResponse({'ok': True, 'at': timezone.localtime(at).strftime('%H:%M') if at else ''})


@staff_required
@never_cache
def team_report(request):
    _guard(request)
    today = wt.local_day()
    day = _day(request.GET.get('day') or request.POST.get('day'), today)
    report = svc.report_for(day)
    if request.method == 'POST':
        notes = {k: request.POST.get(k, '') for k in ('issues', 'decisions', 'priorities')}
        try:
            if request.POST.get('action') == 'send':
                report = svc.send(day, request.user, **notes)
                messages.success(request, f"Report sent to {', '.join(report.sent_to)}.")
            else:
                svc.save(day, request.user, **notes)
                messages.success(request, 'Report saved.')
        except svc.ReportError as exc:
            messages.error(request, str(exc))
        return redirect(reverse('crm:team_report') + f'?day={day.isoformat()}')
    live = report.summary if report and report.is_sent else svc.summary(day)
    return render(request, 'crm/teamday/report.html', {
        'day': day, 'today': today, 'report': report, 's': live, 'recipients': svc.recipients(request.user),
        'earlier': TeamDayReport.objects.filter(sent_at__isnull=False).exclude(day=day)[:14],
    })
