"""A contract that ran out without a renewal shows in red, to the executive too."""
from datetime import date

from django.urls import reverse

from crm.models import Contract

from .base import CrmTestCase


class LapsedContractTests(CrmTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.login('sales')
        self.c = Contract.objects.create(client=self.client_obj, owner=self.owner, title='Starter package', status='expired',
                                         start_date=date(2026, 11, 12), end_date=date(2026, 12, 12))
        self.url = reverse('crm:client_detail', args=[self.client_obj.pk])

    def test_executive_sees_it_red_without_a_link_they_cannot_open(self):
        page = self.client.get(self.url + '?tab=contracts')
        self.assertContains(page, 'Contract expired and not renewed')
        self.assertContains(page, 'badge badge-red')
        self.assertContains(page, 'Expired · not renewed')
        self.assertNotContains(page, reverse('crm:contract_detail', args=[self.c.pk]))

    def test_owner_sees_it_red_in_the_list_and_on_the_contract(self):
        self.login('owner')
        for url in (reverse('crm:contract_list'), reverse('crm:contract_detail', args=[self.c.pk])):
            self.assertContains(self.client.get(url), 'Expired · not renewed')

    def test_a_renewed_contract_is_not_called_lapsed(self):
        Contract.objects.create(client=self.client_obj, owner=self.owner, title='Starter package', status='active', previous=self.c,
                                start_date=date(2026, 12, 13), end_date=date(2027, 1, 12))
        self.assertFalse(Contract.objects.get(pk=self.c.pk).lapsed)
        self.assertNotContains(self.client.get(self.url), 'Contract expired and not renewed')
