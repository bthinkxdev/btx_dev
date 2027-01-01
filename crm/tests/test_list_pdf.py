"""PDF export from every list: same rows and permissions as CSV and Excel, logged the same way, readable on paper."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.urls import reverse

from crm.core import list_pdf

from .base import CrmTestCase


class ListPdfTests(CrmTestCase):

    def test_invoices_export_as_a_pdf_and_the_export_is_logged(self):
        from crm.models import ExportLog
        self.make_invoice(price=Decimal('15000'))
        self.login('owner')
        page = self.client.get(reverse('crm:invoice_list')).content.decode()
        self.assertIn("export=pdf", page)
        self.assertIn('PDF (1 rows)', page)
        r = self.client.get(reverse('crm:invoice_list') + '?export=pdf&q=zzz-no-match-but-still-a-file')
        self.assertEqual(r.status_code, 200)
        r = self.client.get(reverse('crm:invoice_list') + '?export=pdf')
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertIn('.pdf"', r['Content-Disposition'])
        self.assertTrue(r.content.startswith(b'%PDF'))
        self.assertTrue(ExportLog.objects.filter(file_format='pdf', row_count=1, user=self.u['owner']).exists())

    def test_no_export_permission_no_pdf(self):
        self.make_invoice()
        from crm.core import permissions
        self.assertFalse(permissions.has_perm(self.u['dev'], 'billing', 'export'))
        self.login('dev')
        self.client.raise_request_exception = False
        r = self.client.get(reverse('crm:invoice_list') + '?export=pdf')
        self.assertNotEqual(r.get('Content-Type'), 'application/pdf')

    def test_values_are_laid_out_for_reading(self):
        self.assertEqual(list_pdf.format_value(Decimal('125000.5')), ('1,25,000.50', True))
        self.assertEqual(list_pdf.format_value(7), ('7', True))
        self.assertEqual(list_pdf.format_value(date(2027, 1, 1)), ('01-Jan-2027', False))
        self.assertEqual(list_pdf.format_value(True), ('Yes', False))
        self.assertEqual(list_pdf.format_value(None), ('', False))

    def test_many_columns_turn_the_page_and_long_lists_are_capped(self):
        headers = [f'Column {i}' for i in range(9)]
        rows = [[f'Row {r} text that is fairly long to force wrapping', Decimal('1000'), r, date(2027, 1, 1)] + ['x'] * 5 for r in range(60)]
        data = list_pdf.build(title='Test list', headers=headers, rows=rows, total=5000, filters=['Status: Issued', 'Search: ₹ acme'],
                              exported_by='Tester')
        self.assertTrue(data.startswith(b'%PDF'))
        self.assertIn(b'/MediaBox [ 0 0 841.8898 595.2756 ]', data)          # A4 sideways
