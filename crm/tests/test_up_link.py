"""Up: every page below the top level names the page it belongs to, and only ever one the person may open."""
from __future__ import annotations

from django.template import Context
from django.test import RequestFactory, SimpleTestCase
from django.urls import resolve, reverse

from crm.core.nav import up_link
from crm.models import Lead, WorkTask

LEADS = {'label': 'MENU', 'items': [{'active': False, 'children': [{'href': '/crm/leads/', 'label': 'All leads'}]}]}


def up(url, menu=(), **objects):
    request = RequestFactory().get(url)
    request.resolver_match = resolve(url)
    return up_link(Context({'request': request, 'menu_groups': list(menu), **objects}))


class UpLinkTests(SimpleTestCase):
    def test_a_record_goes_up_to_its_list_from_the_menu(self):
        self.assertEqual(up(reverse('crm:lead_detail', args=[5]), [LEADS]), {'href': '/crm/leads/', 'label': 'All leads'})

    def test_a_list_outside_the_persons_menu_is_never_offered(self):
        self.assertIsNone(up(reverse('crm:lead_detail', args=[5])))

    def test_a_page_in_the_menu_is_top_level(self):
        self.assertIsNone(up('/crm/leads/', [LEADS]))

    def test_a_page_of_a_record_goes_up_to_that_record_by_name(self):
        lead = Lead(pk=5, name='Ravi')
        self.assertEqual(up(reverse('crm:lead_edit', args=[5]), lead=lead), {'href': '/crm/leads/5/', 'label': str(lead)})

    def test_a_file_goes_up_to_the_task_it_belongs_to_not_a_task_with_the_same_number(self):
        task = WorkTask(pk=7, number='#7')
        self.assertEqual(up(reverse('crm:studio_image', args=[99]), task=task), {'href': '/crm/studio/7/', 'label': '#7'})

    def test_without_the_record_on_the_page_only_an_address_it_extends_is_used(self):
        self.assertEqual(up(reverse('crm:lead_edit', args=[5]))['href'], '/crm/leads/5/')
        self.assertIsNone(up(reverse('crm:studio_image', args=[99])))
