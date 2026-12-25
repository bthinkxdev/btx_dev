"""What the manager sees when someone asks to sign off their day. Built once at the moment of the request and frozen in the round,
so the manager judges what was true then; the person's live pages are a click away.

For everyone: their working time, and every Task Centre task they hold, finished today or coordinated today, with its state, deadline,
time spent and files added today. For salespeople, also: the daily sales figures, the follow-ups due today and what happened to them,
new leads not yet contacted, calls by outcome, and this month's targets against what is achieved so far.

Everything here is plain JSON (numbers as strings where they are money) because it is stored."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, Q
from django.utils import timezone

from crm.core import india
from crm.models import (CompanySettings, FollowUp, Lead, LeadActivity, WorkEvent, WorkTask, WorkTime, WorkVersion)
from crm.models.contact import ContactIntent
from crm.models.leads import OPEN_STAGES
from crm.models.work import ACTIVE, CATEGORY_LABELS
from crm.modules.leads import pool

UNLOGGED_AFTER = timedelta(minutes=30)      # a Call or WhatsApp press with nothing logged after this long counts as unlogged


def _bounds(day: date):
    s = timezone.make_aware(datetime.combine(day, time.min))
    return s, s + timedelta(days=1)


def build(user, day: date, now: datetime | None = None) -> dict:
    from crm.modules.performance import daily
    now = now or timezone.now()
    d = daily.build(user, day, now)
    d['task_rows'] = task_rows(user, day, now)
    if d['sales']:
        d['followups'] = followup_check(user, day, now)
        d['calls_by_outcome'] = calls_by_outcome(user, day)
        d['targets'] = month_targets(user, day, now)
    return d


# ---------------------------------------------------------------- tasks

def task_rows(user, day: date, now: datetime) -> list[dict]:
    """Every task that was this person's work today, the ones needing attention first."""
    s, e = _bounds(day)
    today_q = Q(last_activity_at__gte=s, last_activity_at__lt=e)
    tasks = (WorkTask.objects.filter(archived_at__isnull=True)
             .filter(Q(assignee=user) & (Q(status__in=ACTIVE) | Q(status_changed_at__gte=s, status_changed_at__lt=e))
                     | Q(coordinator=user) & today_q)
             .select_related('client').distinct())
    ids = [t.pk for t in tasks]
    minutes: dict[int, int] = {}
    for w in WorkTime.objects.filter(user=user, task_id__in=ids, started_at__gte=s, started_at__lt=e):
        run = w.minutes if w.ended_at else int((now - w.started_at).total_seconds() // 60)
        minutes[w.task_id] = minutes.get(w.task_id, 0) + max(run, 0)
    files = dict(WorkVersion.objects.filter(task_id__in=ids, uploaded_by=user, uploaded_at__gte=s, uploaded_at__lt=e)
                 .values_list('task_id').annotate(n=Count('id')).values_list('task_id', 'n'))
    actions = dict(WorkEvent.objects.filter(task_id__in=ids, actor=user, created_at__gte=s, created_at__lt=e)
                   .values_list('task_id').annotate(n=Count('id')).values_list('task_id', 'n'))
    rows = []
    for t in tasks:
        rows.append({
            'id': t.pk, 'number': t.number, 'title': t.title, 'client': t.client_name, 'category': CATEGORY_LABELS.get(t.category, t.category),
            'status': t.status, 'status_label': t.status_label, 'tone': t.tone, 'priority': t.priority,
            'deadline': t.deadline.isoformat() if t.deadline else None, 'overdue': bool(t.deadline and t.status in ACTIVE and t.deadline < day),
            'role': 'assigned' if t.assignee_id == user.pk else 'coordinating', 'active': t.status in ACTIVE,
            'minutes': minutes.get(t.pk, 0), 'files': files.get(t.pk, 0), 'actions': actions.get(t.pk, 0),
            'test_result': t.get_test_result_display() if t.test_result else '',
        })
    rows.sort(key=lambda r: (not r['overdue'], not r['active'], r['deadline'] or '9999', r['number'] or ''))
    return rows


# ---------------------------------------------------------------- sales

def followup_check(user, day: date, now: datetime) -> dict:
    """Today's follow-ups and new leads: what was done, moved or left. Only today's work counts; the old backlog never does."""
    s, e = _bounds(day)
    company = CompanySettings.get()
    open_leads = {'lead__archived_at__isnull': True, 'lead__stage__in': OPEN_STAGES, 'lead__work_pool': 'active'}
    left = FollowUp.objects.filter(assignee=user, status='pending', due_at__gte=s, due_at__lt=e, **open_leads).select_related('lead').order_by('due_at')
    since = s - timedelta(days=max(company.signoff_new_lead_days, 1) - 1)
    untouched = Lead.objects.filter(owner=user, stage='new', first_contacted_at__isnull=True, archived_at__isnull=True, work_pool='active',
                                    assigned_at__gte=since, assigned_at__lt=e).order_by('assigned_at')
    cutoff = min(now, e) - UNLOGGED_AFTER
    return {
        'done': FollowUp.objects.filter(assignee=user, status='done', completed_at__gte=s, completed_at__lt=e).count(),
        'moved': LeadActivity.objects.filter(actor=user, kind='follow_up', occurred_at__gte=s, occurred_at__lt=e,
                                             metadata__event='postponed').values('lead_id').distinct().count(),
        'left': [{'lead': f.lead_id, 'code': f.lead.code, 'name': f.lead.name, 'due': timezone.localtime(f.due_at).strftime('%H:%M')}
                 for f in left[:50]],
        'new_leads': [{'lead': l.pk, 'code': l.code, 'name': l.name} for l in untouched[:50]],
        'unlogged': ContactIntent.objects.filter(user=user, clicked_at__gte=s, clicked_at__lt=cutoff, logged_at__isnull=True).count(),
        'parked_review': pool.day_summary(user, day),
    }


def calls_by_outcome(user, day: date) -> list[dict]:
    s, e = _bounds(day)
    labels = dict(LeadActivity.CALL_OUTCOMES)
    counts = dict(LeadActivity.objects.filter(actor=user, kind='call', occurred_at__gte=s, occurred_at__lt=e)
                  .values_list('outcome').annotate(n=Count('id')).values_list('outcome', 'n'))
    return [{'label': labels.get(k, k or 'Not recorded'), 'n': n} for k, n in sorted(counts.items(), key=lambda kv: -kv[1])]


def month_targets(user, day: date, now: datetime) -> dict:
    """This month so far against the month's targets, with where they should be by now."""
    from crm.modules.performance import metrics
    p = metrics.Period('month', day.strftime('%B %Y'), day.replace(day=1), day)
    m = metrics.compute([user.pk], p, now)
    rows = [{'label': r['label'], 'actual': str(r['actual']), 'target': str(r['target'].quantize(Decimal('1'))), 'money': r['money'],
             'pct': r['pct'], 'pace': r['pace'], 'tone': r['tone']}
            for r in metrics.achievement_rows(m, p, india.today()) if r['has']]
    return {'month': p.label, 'has': bool(rows), 'rows': rows}
