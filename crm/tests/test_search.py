"""List search: multi-word and phone-digit matching."""
from __future__ import annotations

from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from crm.models import Lead, LeadSource

from .base import CrmTestCase


class LeadSearchTests(CrmTestCase):
    def setUp(self):
        super().setUp()
        self.login('owner')
        src = LeadSource.objects.first() or LeadSource.objects.create(name='Web', kind='website')
        Lead.objects.create(name='John Mathew', company='Acme Travels', phone='9876543210', source=src, next_follow_up_at=timezone.now() + timedelta(days=1))
        Lead.objects.create(name='Asha Rao', company='Zen Foods', phone='9123456780', source=src, next_follow_up_at=timezone.now() + timedelta(days=1))

    def names(self, q):
        html = self.client.get(reverse('crm:lead_list'), {'q': q}).content.decode()
        return ('John Mathew' in html, 'Asha Rao' in html)

    def test_words_match_across_fields(self):
        self.assertEqual(self.names('john acme'), (True, False))

    def test_phone_with_separators(self):
        self.assertEqual(self.names('+91 98765-43210'), (True, False))

    def test_partial_name(self):
        self.assertEqual(self.names('ash'), (False, True))


class LeadOrderTests(CrmTestCase):
    """The leads list shows the newest lead first unless someone picks another sort."""

    def setUp(self):
        super().setUp()
        self.login('owner')
        src = LeadSource.objects.first() or LeadSource.objects.create(name='Web', kind='website')
        old = Lead.objects.create(name='Older Lead', phone='9000000001', source=src,
                                  next_follow_up_at=timezone.now() + timedelta(hours=1))
        Lead.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=5))
        Lead.objects.create(name='Newest Lead', phone='9000000002', source=src,
                            next_follow_up_at=timezone.now() + timedelta(days=3))

    def html(self, **params):
        return self.client.get(reverse('crm:lead_list'), {'view': 'table', **params}).content.decode()

    def test_newest_first_by_default(self):
        html = self.html()
        self.assertLess(html.index('Newest Lead'), html.index('Older Lead'))

    def test_follow_up_sort_still_available(self):
        html = self.html(sort='next')
        self.assertLess(html.index('Older Lead'), html.index('Newest Lead'))


class LeadNumberTests(CrmTestCase):
    """Every lead has a short number ("L-12") that shows on the list and the lead page, and finds the lead when searched."""

    def setUp(self):
        super().setUp()
        self.login('owner')
        src = LeadSource.objects.first() or LeadSource.objects.create(name='Web', kind='website')
        self.lead = Lead.objects.create(name='Numbered Lead', phone='9000000101', source=src,
                                        next_follow_up_at=timezone.now() + timedelta(days=1))
        self.other = Lead.objects.create(name='Other Lead', phone='9000000102', source=src,
                                         next_follow_up_at=timezone.now() + timedelta(days=1))

    def test_the_number_shows_on_the_list_and_the_lead_page(self):
        code = f'L-{self.lead.pk}'
        self.assertEqual(self.lead.code, code)
        self.assertIn(code, str(self.lead))
        self.assertContains(self.client.get(reverse('crm:lead_list'), {'view': 'table'}), code)
        self.assertContains(self.client.get(reverse('crm:lead_detail', args=[self.lead.pk])), code)

    def test_searching_the_number_finds_the_lead(self):
        for term in (f'L-{self.lead.pk}', f'l{self.lead.pk}', f'L {self.lead.pk}'):
            html = self.client.get(reverse('crm:lead_list'), {'view': 'table', 'q': term}).content.decode()
            self.assertIn('Numbered Lead', html, term)
            self.assertNotIn('Other Lead', html, term)
        top = self.client.get(reverse('crm:search'), {'q': f'L-{self.lead.pk}'}).content.decode()
        self.assertIn('Numbered Lead', top)


class ClientPageLeadNumberTests(CrmTestCase):
    """The client page shows the lead number of the lead it came from and of every deal."""

    def test_origin_and_deals_show_the_lead_number(self):
        self.login('owner')
        src = LeadSource.objects.first() or LeadSource.objects.create(name='Web', kind='website')
        lead = Lead.objects.create(name='Origin Lead', phone='9000000201', source=src, client=self.client_obj,
                                   next_follow_up_at=timezone.now() + timedelta(days=1))
        self.client_obj.source_lead = lead
        self.client_obj.save(update_fields=['source_lead'])
        url = reverse('crm:client_detail', args=[self.client_obj.pk])
        self.assertContains(self.client.get(url), f'L-{lead.pk}')
        self.assertContains(self.client.get(url, {'tab': 'deals'}), f'L-{lead.pk}')
