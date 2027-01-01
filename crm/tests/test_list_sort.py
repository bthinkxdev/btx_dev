"""Every list sorts the same way: a default that is one of its own Sort options, both directions in the Sort menu, and
sortable column headings that show the sort in force. Invoices open newest invoice date first."""
from __future__ import annotations

import importlib
import pkgutil
from datetime import timedelta
from decimal import Decimal

from django.test import SimpleTestCase
from django.urls import reverse

import crm.modules
from crm.core.views import ListPage
from crm.models import Invoice
from crm.tests.base import CrmTestCase


def _list_pages():
    for info in pkgutil.walk_packages(crm.modules.__path__, 'crm.modules.'):
        importlib.import_module(info.name)
    found, todo = set(), list(ListPage.__subclasses__())
    while todo:
        cls = todo.pop()
        found.add(cls)
        todo.extend(cls.__subclasses__())
    return sorted(found, key=lambda c: (c.__module__, c.__name__))


class EveryListSortsTests(SimpleTestCase):
    def test_every_list_offers_sorting_and_defaults_to_one_of_its_options(self):
        pages = _list_pages()
        self.assertGreater(len(pages), 25)
        for cls in pages:
            with self.subTest(cls.__qualname__):
                self.assertTrue(cls.sort_fields, 'no Sort options')
                self.assertIn(cls.default_sort.lstrip('-'), cls.sort_fields)
                for key, (path, label) in cls.sort_fields.items():
                    self.assertTrue(label)
                    model = cls.model
                    for part in path.split('__'):
                        field = model._meta.get_field(part)      # raises if the field does not exist
                        model = field.related_model or model


class InvoiceSortTests(CrmTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.u['owner'])
        self.old, self.new, self.mid = (self.make_invoice(Decimal(p)) for p in ('1000', '2000', '3000'))
        today = self.new.invoice_date
        for inv, days in ((self.old, 40), (self.new, 0), (self.mid, 10)):
            Invoice.objects.filter(pk=inv.pk).update(invoice_date=today - timedelta(days=days))

    def order(self, **params):
        r = self.client.get(reverse('crm:invoice_list'), params)
        self.assertEqual(r.status_code, 200)
        return r, [i.pk for i in r.context['object_list']]

    def test_invoices_open_newest_invoice_date_first_even_when_issued_out_of_order(self):
        r, pks = self.order()
        self.assertEqual(pks, [self.new.pk, self.mid.pk, self.old.pk])
        self.assertEqual(r.context['current_sort'], '-date')
        self.assertEqual(r.context['sort_label'], 'Invoice date: latest first')
        self.assertContains(r, 'Sort by')
        self.assertContains(r, 'aria-sort="descending"')

    def test_the_sort_menu_reverses_it_and_offers_every_option_both_ways(self):
        r, pks = self.order(sort='date')
        self.assertEqual(pks, [self.old.pk, self.mid.pk, self.new.pk])
        labels = [o['label'] for o in r.context['sort_options']]
        self.assertIn('Invoice date: earliest first', labels)
        self.assertIn('Total: highest first', labels)
        self.assertIn('Total: lowest first', labels)
        self.assertEqual(r.context['sort_first']['date'], '-date')

    def test_an_unknown_sort_falls_back_to_the_default(self):
        _, pks = self.order(sort='-hacked')
        self.assertEqual(pks, [self.new.pk, self.mid.pk, self.old.pk])

    def test_text_columns_start_a_to_z(self):
        r = self.client.get(reverse('crm:client_list'))
        self.assertEqual(r.context['sort_first']['name'], 'name')
        self.assertIn('Client name: A to Z', [o['label'] for o in r.context['sort_options']])
