"""The task calendar: every task someone may see, on the day it is due (a meeting on the day it happens), by month or by week.

Built for planning: a developer sees their own work across the month, a lead sees the whole team's, and anything still without a date
is listed underneath so it can be given one. It only reads; every change is made on the task itself.
"""
from __future__ import annotations

import calendar as pycal
from datetime import date, datetime, time, timedelta

from django.db.models import Q
from django.shortcuts import redirect, render
from django.utils import timezone

from crm.core import india, permissions
from crm.core.views import staff_required
from crm.models.work import ACTIVE, ENGINEERING, PRIORITY_RANK

from . import services as svc

GROUPS = [('all', 'All work'), ('engineering', 'Development and QA'), ('design', 'Design and video'),
          ('marketing', 'Ads and campaigns'), ('meeting', 'Meetings')]
GROUP_CATEGORIES = {'engineering': ENGINEERING, 'design': ('photo_edit', 'creative', 'video', 'website'),
                    'marketing': ('advertisement', 'campaign'), 'meeting': ('meeting',)}
GROUP_OF = {c: g for g, cats in GROUP_CATEGORIES.items() for c in cats}
DONE_SHOWN = ('approved', 'delivered')          # finished work stays on its day, greyed, so the month reads as a record too


def _day_of(task) -> date | None:
    if task.is_meeting and task.meeting_at:
        return timezone.localtime(task.meeting_at).date()
    return task.deadline


def _people(user, qs):
    """Whose calendar can be picked: everyone with open work this person may see, when they may see the team."""
    from django.contrib.auth import get_user_model
    ids = qs.filter(status__in=ACTIVE, assignee__isnull=False).values_list('assignee_id', flat=True).distinct()
    return list(get_user_model().objects.filter(pk__in=ids, is_active=True).order_by('first_name', 'username'))


def _base(user, group, who):
    qs = svc.tasks_for(user).filter(archived_at__isnull=True).exclude(status='cancelled')
    if group in GROUP_CATEGORIES:
        qs = qs.filter(category__in=GROUP_CATEGORIES[group])
    if who == 'mine':
        qs = qs.filter(Q(assignee=user) | Q(coordinator=user, assignee__isnull=True))
    elif who.isdigit():
        qs = qs.filter(assignee_id=int(who))
    return qs.select_related('client', 'assignee')


def entries(user, first: date, last: date, *, group: str = 'all', who: str = 'mine') -> dict:
    """{day: [task, ...]} for the days from first to last, most urgent first within a day."""
    lo = timezone.make_aware(datetime.combine(first, time.min))
    hi = timezone.make_aware(datetime.combine(last + timedelta(days=1), time.min))
    qs = _base(user, group, who).filter(status__in=list(ACTIVE) + list(DONE_SHOWN))
    qs = qs.filter(Q(deadline__range=(first, last)) | Q(category='meeting', meeting_at__gte=lo, meeting_at__lt=hi))
    today = india.today()
    by_day: dict[date, list] = {}
    for t in qs:
        day = _day_of(t)
        if day is None or not first <= day <= last:
            continue
        t.cal_done = t.status in DONE_SHOWN
        t.cal_late = not t.cal_done and day < today
        t.cal_group = GROUP_OF.get(t.category, 'other')
        by_day.setdefault(day, []).append(t)
    for items in by_day.values():
        items.sort(key=lambda t: (t.cal_done, -PRIORITY_RANK.get(t.priority, 1), t.number or ''))
    return by_day


@staff_required
def task_calendar(request):
    user = request.user
    permissions.require(user, svc.MODULE, 'view', request)
    if permissions.is_client(user):
        return redirect('crm:studio_home')
    today = india.today()
    group = request.GET.get('group', 'all')
    group = group if group in dict(GROUPS) else 'all'
    can_team = permissions.has_perm(user, svc.MODULE, 'assign') or permissions.has_scope(user, svc.MODULE, 'view', 'team')
    who = request.GET.get('who', 'mine')
    if who not in ('mine', 'all') and not (who.isdigit() and can_team):
        who = 'mine'
    is_phone = 'Mobi' in request.META.get('HTTP_USER_AGENT', '')
    view = request.GET.get('view', 'week' if is_phone else 'month')
    view = view if view in ('week', 'month') else 'month'
    ctx = {'view': view, 'today': today, 'group': group, 'groups': GROUPS, 'who': who, 'can_team': can_team}
    if view == 'week':
        start = today - timedelta(days=today.weekday())
        try:
            start = date.fromisoformat(request.GET['start']) if request.GET.get('start') else start
        except ValueError:
            pass
        days = [start + timedelta(days=i) for i in range(7)]
        by_day = entries(user, days[0], days[-1], group=group, who=who)
        ctx.update({'week': [(d, by_day.get(d, [])) for d in days], 'start': start,
                    'selected_day': today if days[0] <= today <= days[-1] else days[0],
                    'prev_start': (start - timedelta(days=7)).isoformat(), 'next_start': (start + timedelta(days=7)).isoformat()})
    else:
        try:
            current = date(int(request.GET.get('year', today.year)), int(request.GET.get('month', today.month)), 1)
        except (ValueError, TypeError):
            current = today.replace(day=1)
        weeks = pycal.Calendar(firstweekday=0).monthdatescalendar(current.year, current.month)
        by_day = entries(user, weeks[0][0], weeks[-1][-1], group=group, who=who)
        ctx.update({'weeks': [[(d, by_day.get(d, [])) for d in w] for w in weeks], 'current': current,
                    'prev': (current - timedelta(days=1)).replace(day=1), 'next': india.add_months(current, 1)})
    base = _base(user, group, who)
    undated = base.filter(status__in=ACTIVE, deadline__isnull=True).exclude(category='meeting')
    first_few = sorted(undated.order_by('-id')[:40], key=lambda t: -PRIORITY_RANK.get(t.priority, 1))[:12]
    for t in first_few:
        t.cal_group = GROUP_OF.get(t.category, 'other')
    ctx.update({'undated': first_few, 'undated_count': undated.count(),
                'overdue_count': base.filter(status__in=ACTIVE, deadline__lt=today).exclude(category='meeting').count(),
                'people': _people(user, svc.tasks_for(user)) if can_team else []})
    return render(request, 'crm/studio/calendar.html', ctx)
