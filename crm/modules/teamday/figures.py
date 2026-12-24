"""The live figures beside the manager's checklist. Each is a small read of one module, computed for the day the page shows.

A figure is {'value': str, 'sub': str, 'url': str, 'tone': 'green' | 'amber' | 'red' | ''}. Figures read only what the module itself
exposes, so a figure always agrees with the page its link opens."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from crm.models import (AdRecord, Contract, DaySignoff, Deliverable, FollowUp, Invoice, Lead, LeadActivity, Quotation, TeamDayReport,
                        Ticket, WorkPeriod, WorkTask)
from crm.models.billing import INV_ISSUED, INV_PARTIAL
from crm.models.deliverables import OPEN_STATUSES as DELIVERABLE_OPEN
from crm.models.leads import OPEN_STAGES
from crm.models.work import ACTIVE, ENGINEERING
from crm.modules.performance.daily import HANDED_ON

from .checklist import figure_keys

REVISIONS = ('changes_internal', 'revision_requested', 'revision_in_progress')


def _bounds(day: date):
    s = timezone.make_aware(datetime.combine(day, time.min))
    return s, s + timedelta(days=1)


def _fig(value, sub='', url='', tone='') -> dict:
    return {'value': str(value), 'sub': sub, 'url': url, 'tone': tone}


def _count(n: int, sub: str, url: str, bad: str = '') -> dict:
    """A count where any number above zero needs attention, in amber, or red when `bad` says so."""
    return _fig(n, sub, url, (bad or 'amber') if n else 'green')


class Figures:
    """Everything the page needs for one day, read once and shared between the figures."""

    def __init__(self, day: date, people: list, departments: dict):
        self.day, self.people, self.departments = day, people, departments     # departments: {name: [users]}
        self.start, self.end = _bounds(day)
        self.tasks = WorkTask.objects.filter(archived_at__isnull=True)
        self.worked = set(WorkPeriod.objects.filter(day=day, user__in=people).values_list('user_id', flat=True))
        self.signoffs = {s.user_id: s for s in DaySignoff.objects.filter(day=day, user__in=people)}
        self.studio = reverse('crm:studio_list')

    def get(self, key: str) -> dict | None:
        name, _, arg = key.partition(':')
        fn = getattr(self, f'f_{name}', None)
        return fn(arg) if arg else fn() if fn else None

    def all(self) -> dict:
        return {k: self.get(k) for k in figure_keys()}

    # ---------------------------------------------------------------- reports

    def f_last_report(self):
        r = TeamDayReport.objects.filter(day__lt=self.day, sent_at__isnull=False).first()
        if r is None:
            return _fig('None', 'No report sent yet', reverse('crm:team_report'))
        return _fig(f'{r.day:%d %b}', 'Last report sent', reverse('crm:team_report') + f'?day={r.day.isoformat()}')

    def f_last_issues(self):
        r = TeamDayReport.objects.filter(day__lt=self.day, sent_at__isnull=False).first()
        lines = [ln for ln in (r.issues if r else '').splitlines() if ln.strip()]
        url = reverse('crm:team_report') + (f'?day={r.day.isoformat()}' if r else '')
        return _count(len(lines), 'open from the last report' if lines else 'nothing open', url)

    def f_report_today(self):
        r = TeamDayReport.objects.filter(day=self.day).first()
        url = reverse('crm:team_report') + f'?day={self.day.isoformat()}'
        if r and r.is_sent:
            return _fig('Sent', timezone.localtime(r.sent_at).strftime('%H:%M'), url, 'green')
        return _fig('Draft' if r else 'Not started', 'today\'s report', url, 'amber')

    # ---------------------------------------------------------------- tasks

    def f_tasks_due_today(self):
        n = self.tasks.filter(status__in=ACTIVE, deadline=self.day).count()
        return _fig(n, 'due today', f'{self.studio}?quick=active')

    def f_urgent_tasks(self):
        return _count(self.tasks.filter(status__in=ACTIVE, priority='urgent').count(), 'urgent and open', f'{self.studio}?priority=urgent', 'red')

    def f_tasks_overdue(self):
        return _count(self.tasks.filter(status__in=ACTIVE, deadline__lt=self.day).count(), 'past their deadline', f'{self.studio}?quick=overdue', 'red')

    def f_finished_today(self):
        n = self.tasks.filter(status__in=HANDED_ON, status_changed_at__gte=self.start, status_changed_at__lt=self.end).count()
        return _fig(n, 'finished or sent for review today', self.studio)

    def f_unassigned(self):
        return _count(self.tasks.filter(status__in=ACTIVE, assignee__isnull=True).count(), 'without anyone on them', f'{self.studio}?quick=unassigned')

    def f_revisions(self):
        return _count(self.tasks.filter(status__in=REVISIONS).count(), 'creatives being changed', f'{self.studio}?quick=revisions')

    def f_with_client(self):
        return _fig(self.tasks.filter(status='client_review').count(), 'waiting for the client', f'{self.studio}?quick=client')

    def f_department_tasks(self, dept):
        users = self.departments.get(dept, [])
        if not users:
            return _fig('—', 'nobody in this department yet')
        open_ = self.tasks.filter(status__in=ACTIVE, assignee__in=users)
        late = open_.filter(deadline__lt=self.day).count()
        return _fig(open_.count(), f'open, {late} late' if late else 'open, none late', self.studio, 'red' if late else '')

    # ---------------------------------------------------------------- engineering

    def _eng(self):
        return self.tasks.filter(status__in=ACTIVE, category__in=ENGINEERING)

    def f_engineering_open(self):
        return _fig(self._eng().count(), 'development, bug and QA tasks open', f'{self.studio}?category=development')

    def f_bugs_open(self):
        return _count(self._eng().filter(category='bug').count(), 'bugs open', f'{self.studio}?category=bug', 'red')

    def f_engineering_blocked(self):
        n = (self.tasks.filter(category__in=ENGINEERING).filter(Q(status='on_hold') | Q(status__in=ACTIVE, test_result='blocked')).count())
        return _count(n, 'on hold or blocked', f'{self.studio}?category=development')

    def f_engineering_due_soon(self):
        n = self._eng().filter(deadline__lte=self.day + timedelta(days=2)).count()
        return _count(n, 'due in the next two days or late', f'{self.studio}?category=development')

    def f_tests_failing(self):
        return _count(self._eng().filter(category='qa', test_result='failed').count(), 'tests failing', f'{self.studio}?category=qa', 'red')

    # ---------------------------------------------------------------- people

    def f_present(self, dept):
        users = self.departments.get(dept, [])
        if not users:
            return _fig('—', 'nobody tracked in this department')
        n = sum(1 for u in users if u.pk in self.worked)
        return _fig(f'{n} of {len(users)}', 'started their day', reverse('crm:team_today') + '#people', 'green' if n == len(users) else 'amber')

    def _signoff_counts(self, users):
        done = sum(1 for u in users if (s := self.signoffs.get(u.pk)) and s.status == 'approved')
        waiting = sum(1 for u in users if (s := self.signoffs.get(u.pk)) and s.status == 'requested')
        due = sum(1 for u in users if u.pk in self.worked)
        return done, waiting, due

    def f_signoffs(self, dept):
        users = self.departments.get(dept, [])
        if not users:
            return _fig('—', 'nobody tracked in this department')
        done, waiting, due = self._signoff_counts(users)
        sub = f'{waiting} waiting' if waiting else 'signed off'
        return _fig(f'{done} of {due}', sub, reverse('crm:signoff_queue'), 'green' if due and done == due else ('amber' if due else ''))

    def f_signoffs_all(self):
        done, waiting, due = self._signoff_counts(self.people)
        return _fig(f'{done} of {due}', 'days signed off', reverse('crm:signoff_queue'), 'green' if due and done == due else ('amber' if due else ''))

    def f_signoffs_waiting(self):
        n = sum(1 for s in self.signoffs.values() if s.status == 'requested')
        return _count(n, 'waiting for your decision', reverse('crm:signoff_queue'))

    # ---------------------------------------------------------------- sales

    def f_leads_given_today(self):
        n = Lead.objects.filter(assigned_at__gte=self.start, assigned_at__lt=self.end).count()
        return _fig(n, 'leads given out today', reverse('crm:lead_list'))

    def f_followups_overdue(self):
        n = FollowUp.objects.filter(status='pending', due_at__lt=timezone.now(), lead__archived_at__isnull=True, lead__stage__in=OPEN_STAGES,
                                    lead__work_pool='active').count()
        return _count(n, 'follow-ups overdue', reverse('crm:followup_calendar'), 'red')

    def f_followups_done_today(self):
        n = FollowUp.objects.filter(status='done', completed_at__gte=self.start, completed_at__lt=self.end).count()
        return _fig(n, 'follow-ups done today', reverse('crm:followup_calendar'))

    def f_calls_today(self):
        n = LeadActivity.objects.filter(kind='call', occurred_at__gte=self.start, occurred_at__lt=self.end).count()
        return _fig(n, 'calls logged today', reverse('crm:lead_list'))

    def f_enquiries_today(self):
        n = Lead.objects.filter(created_at__gte=self.start, created_at__lt=self.end).count()
        return _fig(n, 'new enquiries today', reverse('crm:lead_list'))

    def f_won_today(self):
        n = Lead.objects.filter(won_at__gte=self.start, won_at__lt=self.end).count()
        return _fig(n, 'won today', reverse('crm:lead_list'), 'green' if n else '')

    def f_quotes_today(self):
        n = Quotation.objects.filter(sent_at__gte=self.start, sent_at__lt=self.end).count()
        return _fig(n, 'quotations sent today', reverse('crm:quotation_list'))

    def f_monthly_clients(self):
        n = Contract.objects.filter(status='active').values('client_id').distinct().count()
        return _fig(n, 'clients on an active contract', reverse('crm:contract_list'))

    # ---------------------------------------------------------------- delivery and money

    def f_plan_due_week(self):
        qs = Deliverable.objects.filter(status__in=DELIVERABLE_OPEN, due_date__lte=self.day + timedelta(days=7))
        late = qs.filter(due_date__lt=self.day).count()
        return _fig(qs.count(), f'plan items due this week, {late} late' if late else 'plan items due this week', reverse('crm:deliverable_list'),
                    'red' if late else '')

    def f_ads_live(self):
        return _fig(AdRecord.objects.filter(status='live').count(), 'ads running', reverse('crm:studio_ads'))

    def f_tickets_open(self):
        qs = Ticket.objects.filter(status__in=('open', 'in_progress', 'waiting'))
        late = qs.filter(sla_due_at__lt=timezone.now()).count()
        return _fig(qs.count(), f'open, {late} past their promise' if late else 'complaints and requests open', reverse('crm:ticket_list'),
                    'red' if late else ('amber' if qs.exists() else 'green'))

    def f_collections_overdue(self):
        n = Invoice.objects.filter(status__in=(INV_ISSUED, INV_PARTIAL), due_date__lt=self.day).count()
        return _count(n, 'invoices past due', reverse('crm:invoice_list'), 'red')

    def f_promises_due(self):
        n = Invoice.objects.filter(status__in=(INV_ISSUED, INV_PARTIAL), promise_date__isnull=False, promise_date__lte=self.day).count()
        return _count(n, 'payment promises due', reverse('crm:invoice_list'))
