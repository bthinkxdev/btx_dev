"""Sign-off pages: the person's own request page, the reviewer's queue and the review page with its decision."""
from __future__ import annotations

from datetime import timedelta

from django.contrib import messages
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from crm.core import permissions
from crm.core.views import staff_required
from crm.models import DaySignoff, SignoffFile
from crm.modules.performance import daylog
from crm.modules.worktime import services as wt

from . import review
from . import services as svc


def _reviewable_people(actor) -> list:
    """The tracked people whose days this person can review: those they manage, directly or further down."""
    if permissions.is_super_admin(actor):
        return [u for u in wt.tracked_users() if u.pk != actor.pk]
    return [u for u in wt.tracked_users() if any(m.pk == actor.pk for m in svc._chain(u))]


# ---------------------------------------------------------------- the person's own day

@staff_required
@never_cache
def my_signoff(request):
    u = request.user
    day = wt.local_day()
    if not svc.applies_to(u, day):
        return redirect('crm:my_day')
    s = svc.today_for(u)
    allowed, why = svc.logout_allowed(u)
    ctx = {'s': s, 'rounds': list(s.rounds.prefetch_related('files').order_by('-seq')) if s else [], 'day': day,
           'can_ask': s is None or s.status == 'returned', 'can_sign_out': allowed, 'why': why, 'required': svc.required(),
           'reviewers': svc.names(svc.deciders(u, day))}
    if ctx['can_ask']:
        ctx['r'] = review.build(u, day, timezone.now())
    return render(request, 'crm/signoff/mine.html', ctx)


@staff_required
@never_cache
def my_signoff_status(request):
    """Checked by the waiting page. Once the day is approved the device is signed out, so this answers 401 and the page reloads
    onto the sign-in page with the day's report."""
    s = svc.today_for(request.user)
    return JsonResponse({'status': s.status if s else ''})


@staff_required
@require_POST
def signoff_request(request):
    try:
        s = svc.request(request.user, note=request.POST.get('note', ''), files=request.FILES.getlist('files'))
        messages.success(request, f'Sent to {svc.names(svc.deciders(s.user, s.day, s.reviewer))}. You are signed out when your day is approved.')
    except svc.SignoffError as exc:
        messages.error(request, str(exc))
    return redirect('crm:my_signoff')


# ---------------------------------------------------------------- reviewers

@staff_required
@never_cache
def signoff_queue(request):
    u = request.user
    people = _reviewable_people(u)
    day = wt.local_day()
    today = {s.user_id: s for s in DaySignoff.objects.filter(day=day, user__in=people)}
    worked = {uid: days.get(day) for uid, days in wt.range_summaries([p.pk for p in people], day, day).items()}
    rows = [{'user': p, 's': today.get(p.pk), 'time': worked.get(p.pk)} for p in people]
    rows.sort(key=lambda r: ({'requested': 0, 'returned': 1, None: 2, 'missed': 3, 'approved': 4}[r['s'].status if r['s'] else None],
                             r['user'].first_name))
    earlier = (DaySignoff.objects.filter(day__lt=day, day__gte=day - timedelta(days=7), user__in=people)
               .exclude(status='approved').select_related('user').order_by('-day'))
    return render(request, 'crm/signoff/queue.html', {'waiting': svc.waiting_for(u), 'rows': rows, 'earlier': earlier, 'day': day})


@staff_required
@never_cache
def signoff_detail(request, pk):
    s = get_object_or_404(DaySignoff.objects.select_related('user', 'reviewer', 'decided_by'), pk=pk)
    if not svc.can_view(request.user, s):
        raise Http404
    rounds = list(s.rounds.select_related('decided_by').prefetch_related('files').order_by('-seq'))
    return render(request, 'crm/signoff/detail.html', {
        's': s, 'rounds': rounds, 'current': rounds[0] if rounds else None, 'r': rounds[0].review if rounds else None,
        'sent_to': svc.names(svc.deciders(s.user, s.day, s.reviewer)),
        'log': daylog.entries(s.user, s.day),
        'can_decide': s.status == 'requested' and svc.can_review(request.user, s)})


@staff_required
@require_POST
def signoff_decide(request, pk):
    s = get_object_or_404(DaySignoff, pk=pk)
    approve = request.POST.get('decision') == 'approve'
    try:
        svc.decide(s, request.user, approve=approve, reason=request.POST.get('reason', ''))
        who = svc._name(s.user)
        messages.success(request, f"{who}'s day is signed off." if approve else f'Returned to {who}.')
    except svc.SignoffError as exc:
        messages.error(request, str(exc))
        return redirect('crm:signoff_detail', pk=s.pk)
    return redirect('crm:signoff_queue')


@staff_required
def signoff_file(request, pk):
    f = get_object_or_404(SignoffFile.objects.select_related('round__signoff'), pk=pk)
    if not svc.can_view(request.user, f.round.signoff):
        raise Http404
    try:
        resp = FileResponse(f.file.open('rb'), as_attachment=not f.original_name.lower().endswith(('.png', '.jpg', '.jpeg', '.webp', '.pdf')),
                            filename=f.original_name)
    except FileNotFoundError as exc:
        raise Http404 from exc
    resp['X-Content-Type-Options'] = 'nosniff'
    resp['Cache-Control'] = 'private, no-store'
    return resp
