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
