"""My Day as a home screen: real counts, a short list, money to collect and lapsed contracts."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from crm.models import Contract, FollowUp, Lead, LeadSource

from .base import CrmTestCase


class MyDayHomeTests(CrmTestCase):
    def setUp(self):
        super().setUp()
        self.me = self.login('sales')
        self.source = LeadSource.objects.first() or LeadSource.objects.create(name='Referral')

    def page(self):
        r = self.client.get(reverse('crm:my_day'))
        self.assertEqual(r.status_code, 200)
        return r

    def leads(self, n, **extra):
        return [Lead.objects.create(name=f'Lead {i}', phone=f'+9198765432{i:02d}', owner=self.me, source=self.source,
                                    next_follow_up_at=timezone.now(), **extra) for i in range(n)]

    def test_counts_are_the_real_counts_even_when_the_list_is_shortened(self):
        past = timezone.now() - timedelta(days=3)
        for lead in self.leads(8, stage='contacted', first_contacted_at=past):
            FollowUp.objects.create(lead=lead, assignee=self.me, due_at=past, kind='call')
        r = self.page()
        self.assertEqual((r.context['overdue_count'], len(r.context['overdue'])), (8, 5))
        self.assertContains(r, 'See all 8')

    def test_new_leads_are_counted_in_full(self):
        self.leads(7, stage='new')
        r = self.page()
        self.assertEqual((r.context['waiting_count'], len(r.context['waiting'])), (7, 5))

    def test_it_opens_on_the_first_list_that_has_something_in_it(self):
        self.assertEqual(self.page().context['first_tab'], 'today')
        self.leads(1, stage='new')
        self.assertEqual(self.page().context['first_tab'], 'new')

    def test_money_owed_by_my_clients_is_on_the_page(self):
        inv = self.make_invoice(price=Decimal('10000'))
        r = self.page()
        self.assertEqual(r.context['collect_total'], inv.balance)
        self.assertContains(r, 'Acme')

    def test_somebody_elses_clients_are_not(self):
        self.make_invoice(price=Decimal('10000'))
        self.login('sales_b')
        self.assertEqual(self.page().context['collect_total'], 0)

    def test_a_contract_that_ran_out_is_flagged_until_it_is_renewed(self):
        old = Contract.objects.create(client=self.client_obj, owner=self.me, title='Starter', status='expired',
                                      start_date=date(2026, 11, 12), end_date=date(2026, 12, 12))
        self.assertContains(self.page(), 'Acme: contract expired, not renewed')
        Contract.objects.create(client=self.client_obj, owner=self.me, title='Starter', status='active', previous=old,
                                start_date=date(2026, 12, 13), end_date=date(2027, 1, 12))
        self.assertNotContains(self.page(), 'contract expired, not renewed')
