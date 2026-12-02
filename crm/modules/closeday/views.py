"""Close Day page, screenshot evidence, manager review and the live board."""
from __future__ import annotations

from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from crm.core import audit, india, permissions
from crm.core.views import get_scoped, staff_required
from crm.models import DayClose, DayEvidence, FollowUp, Lead, LeadActivity
from crm.models.contact import ContactIntent
from crm.models.leads import OPEN_STAGES
from crm.modules.worktime import services as wt
from crm.modules.worktime.views import can_see_team, visible_users

from . import services as svc

MODULE = 'attendance'


def _team_ids(user) -> set:
    return {u.pk for u in visible_users(user)} if can_see_team(user) else set()


# ---------------------------------------------------------------- the person's own page

@staff_required
@never_cache
def close_day(request):
    user = request.user
    if not svc.applies_to(user):
        return redirect('crm:my_day')
    g = svc.gate(user)
    ctx = {'g': g, 'mode': svc.mode(), 'today': g['day'], 'evidence': DayEvidence.objects.filter(user=user, day=g['day']),
           'my_leads': Lead.objects.filter(owner=user, stage__in=OPEN_STAGES, archived_at__isnull=True, work_pool='active')
           .order_by('name')[:200]}
    return render(request, 'crm/closeday/close_day.html', ctx)


@staff_required
@require_POST
def close_day_submit(request):
    """Close the day, then sign out the normal way so the daily report is made and shown."""
    user = request.user
    if not svc.applies_to(user):
        return redirect('crm:my_day')
    try:
        svc.close_day(user)
    except svc.CloseDayError as exc:
        messages.error(request, str(exc))
        return redirect('crm:close_day')
    from crm.modules.auth.views import logout_view
    return logout_view(request)


@staff_required
@require_POST
def evidence_upload(request):
    user = request.user
    if not svc.applies_to(user):
        return redirect('crm:my_day')
    files = request.FILES.getlist('image')
    if not files:
        messages.error(request, 'Choose a screenshot to upload.')
        return redirect('crm:close_day')
    lead = None
    if request.POST.get('lead', '').isdigit():
        lead = Lead.objects.filter(pk=int(request.POST['lead'])).first()
    added = 0
    for f in files[:10]:
        try:
            svc.add_evidence(user, f, lead=lead, kind=request.POST.get('kind', 'call'), note=request.POST.get('note', ''))
            added += 1
        except svc.CloseDayError as exc:
            messages.error(request, f'{f.name}: {exc}')
    if added:
        messages.success(request, f'{added} screenshot(s) uploaded.')
    return redirect('crm:close_day')


@staff_required
def evidence_file(request, pk):
    """The screenshot itself: only its owner and the managers who see that person."""
    row = get_object_or_404(DayEvidence, pk=pk)
    if row.user_id != request.user.pk and row.user_id not in _team_ids(request.user):
        permissions.denied(request.user, MODULE, 'view', request)
    try:
        resp = FileResponse(row.image.open('rb'), content_type='image/' + row.original_name.rsplit('.', 1)[-1].lower().replace('jpg', 'jpeg'))
    except FileNotFoundError as exc:
        raise Http404 from exc
    resp['Content-Disposition'] = 'inline'
    resp['X-Content-Type-Options'] = 'nosniff'
    resp['Cache-Control'] = 'private, no-store'
    return resp


# ---------------------------------------------------------------- managers

@staff_required
@require_POST
def evidence_review(request, pk, action):
    row = get_object_or_404(DayEvidence, pk=pk)
    if row.user_id not in _team_ids(request.user):
        permissions.denied(request.user, MODULE, 'view', request)
    try:
        svc.review_evidence(row, request.user, accept=action == 'accept', note=request.POST.get('note', ''))
        messages.success(request, 'Screenshot accepted.' if action == 'accept' else 'Screenshot rejected.')
    except svc.CloseDayError as exc:
        messages.error(request, str(exc))
    return redirect(request.POST.get('next') or 'crm:live_board')


@staff_required
@require_POST
def override(request, pk):
    person = get_object_or_404(get_user_model(), pk=pk)
    if person.pk == request.user.pk or person.pk not in _team_ids(request.user):
        permissions.denied(request.user, MODULE, 'view', request)
    try:
        svc.close_day(person, actor=request.user, reason=request.POST.get('reason', ''))
        messages.success(request, f'Closed the day for {person.get_full_name() or person.get_username()}.')
    except svc.CloseDayError as exc:
        messages.error(request, str(exc))
    return redirect('crm:live_board')


def _row(person, now, today):
    s = wt.day_summary(person, today, now)
    g = svc.gate(person, today, now)
    active = {'lead__archived_at__isnull': True, 'lead__stage__in': OPEN_STAGES, 'lead__work_pool': 'active'}
    overdue = FollowUp.objects.filter(assignee=person, status='pending', due_at__lt=now, **active).count()
    start = svc._bounds(today)[0]
    acts = LeadActivity.objects.filter(actor=person, occurred_at__gte=start, kind__in=['call', 'whatsapp', 'meeting', 'email'])
    return {
        'user': person, 'state': s['state'], 'worked': s['worked_text'], 'first_in': s['first_in'],
        'break_text': s['break_text'], 'g': g, 'overdue': overdue,
        'calls': acts.filter(kind='call').count(), 'messages': acts.filter(kind='whatsapp').count(),
        'legacy': Lead.objects.filter(owner=person, work_pool='legacy', stage__in=OPEN_STAGES, archived_at__isnull=True).count(),
        'pending_evidence': DayEvidence.objects.filter(user=person, day=today, status='pending').count(),
        'closed': g['closed'],
    }


@staff_required
@never_cache
def live_board(request):
    """Who is working, who is on a break, and who is on track to close the day: refreshed every half minute."""
    if not can_see_team(request.user):
        permissions.denied(request.user, MODULE, 'view', request)
    now = timezone.now()
    today = india.today()
    people = [u for u in visible_users(request.user) if svc.applies_to(u)]
    rows = [_row(u, now, today) for u in people]
    order = {'break': 0, 'working': 1, 'off': 2, 'none': 3}
    rows.sort(key=lambda r: (order.get(r['state'], 4), -r['g']['blockers'], r['user'].first_name))
    totals = {'working': sum(r['state'] == 'working' for r in rows), 'on_break': sum(r['state'] == 'break' for r in rows),
              'not_in': sum(r['state'] in ('none',) for r in rows), 'closed': sum(bool(r['closed']) for r in rows),
              'left': sum(r['g']['blockers'] for r in rows), 'overdue': sum(r['overdue'] for r in rows)}
    evidence = [e for e in DayEvidence.objects.filter(day=today, user__in=[u.pk for u in people]).select_related('user', 'lead')]
    ctx = {'rows': rows, 'totals': totals, 'today': today, 'now': now, 'mode': svc.mode(), 'evidence': evidence,
           'missed': DayClose.objects.filter(status='missed', day__gte=today - timedelta(days=7), user__in=[u.pk for u in people])
           .select_related('user').order_by('-day')[:20]}
    template = 'crm/closeday/_board_rows.html' if request.GET.get('partial') else 'crm/closeday/live_board.html'
    return render(request, template, ctx)


# ---------------------------------------------------------------- click tracking

@staff_required
@require_POST
def contact_intent(request):
    """The CRM call or WhatsApp button was pressed. Recorded as intent only; the logged activity that follows proves it."""
    channel = request.POST.get('channel', '')
    if channel not in ('call', 'whatsapp') or not request.POST.get('lead', '').isdigit():
        return JsonResponse({'ok': False}, status=400)
    lead = get_scoped(request, Lead, int(request.POST['lead']), 'leads', 'view')
    recent = timezone.now() - timedelta(seconds=10)
    if not ContactIntent.objects.filter(user=request.user, lead=lead, channel=channel, clicked_at__gte=recent).exists():
        ContactIntent.objects.create(user=request.user, lead=lead, channel=channel, page=request.POST.get('page', '')[:30])
    return HttpResponse(status=204)
