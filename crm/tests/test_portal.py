"""A customer's own account page: they see only their own issued invoices, payments and contracts, and download their invoices and receipts."""
from __future__ import annotations

from decimal import Decimal

from django.urls import reverse

from crm.core import permissions
from crm.models import Client, UserProfile
from crm.modules.studio import services as studio
from crm.tests.base import CrmTestCase


class PortalCase(CrmTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.other_client = Client.objects.create(legal_name='Other Boutique', display_name='Other', owner=cls.u['sales_b'],
                                                 billing_state='32', email='o@example.test', phone='+919876500000')
        cls.me, _ = studio.create_client_login(cls.client_obj, cls.u['manager'], username='acmeuser', full_name='Asha Menon')
        cls.them, _ = studio.create_client_login(cls.other_client, cls.u['manager'], username='otheruser', full_name='Omar Khan')
        UserProfile.objects.filter(user__in=[cls.me, cls.them]).update(must_change_password=False)

    def setUp(self):
        super().setUp()
        for u in (self.me, self.them):
            permissions.clear_cache(u)


class ClientAccountTests(PortalCase):
    def test_a_customer_sees_their_issued_invoices_and_what_they_owe(self):
        issued = self.make_invoice(Decimal('10000'))
        draft = self.make_invoice(Decimal('5000'), issue=False)
        self.client.force_login(self.me)
        r = self.client.get(reverse('crm:client_account'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual([i.pk for i in r.context['invoices']], [issued.pk])
        self.assertNotIn(draft.pk, [i.pk for i in r.context['invoices']])
        self.assertEqual(r.context['due'], issued.balance)
        self.assertContains(r, issued.number)

    def test_another_customer_sees_none_of_it(self):
        inv = self.make_invoice(Decimal('10000'))
        self.client.force_login(self.them)
        r = self.client.get(reverse('crm:client_account'))
        self.assertEqual(r.context['invoices'], [])
        self.assertEqual(r.context['due'], 0)
        self.assertNotContains(r, inv.number)
        self.assertEqual(self.client.get(reverse('crm:client_invoice_pdf', args=[inv.pk])).status_code, 404)

    def test_a_customer_can_download_their_own_invoice_but_not_a_draft(self):
        inv = self.make_invoice(Decimal('10000'))
        draft = self.make_invoice(Decimal('5000'), issue=False)
        self.client.force_login(self.me)
        r = self.client.get(reverse('crm:client_invoice_pdf', args=[inv.pk]) + '?download=1')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertIn('attachment', r['Content-Disposition'])
        self.assertEqual(self.client.get(reverse('crm:client_invoice_pdf', args=[draft.pk])).status_code, 404)

    def test_the_home_page_and_menu_lead_to_the_account(self):
        self.make_invoice(Decimal('10000'))
        self.client.force_login(self.me)
        r = self.client.get(reverse('crm:studio_home'))
        self.assertContains(r, reverse('crm:client_account'))
        self.assertContains(r, 'To pay on your invoices')

    def test_staff_are_sent_to_their_own_home(self):
        self.client.force_login(self.u['owner'])
        self.assertRedirects(self.client.get(reverse('crm:client_account')), reverse('crm:home'), fetch_redirect_response=False)
        inv = self.make_invoice(Decimal('10000'))
        self.assertEqual(self.client.get(reverse('crm:client_invoice_pdf', args=[inv.pk])).status_code, 404)


class ClientReceiptTests(PortalCase):
    def pay(self, inv, verify=True):
        from crm.modules.payments import services as ps
        p = ps.record_manual(self.u['finance'], client=self.client_obj, invoice=inv, amount=inv.balance, payment_date=inv.invoice_date,
                             method='upi', reference_number='UTR-PORTAL')
        if verify:
            with self.captureOnCommitCallbacks(execute=True):
                p = ps.verify_manual(p, self.u['finance2'])
        p.refresh_from_db()
        return p

    def test_a_payment_being_checked_shows_without_a_receipt(self):
        p = self.pay(self.make_invoice(Decimal('10000')), verify=False)
        self.client.force_login(self.me)
        r = self.client.get(reverse('crm:client_account'))
        self.assertEqual([x.pk for x in r.context['checking']], [p.pk])
        self.assertEqual(r.context['payments'], [])
        self.assertNotContains(r, reverse('crm:client_receipt_pdf', args=[p.pk]))
        self.assertEqual(self.client.get(reverse('crm:client_receipt_pdf', args=[p.pk])).status_code, 404)

    def test_a_verified_payment_gives_a_receipt_to_download(self):
        p = self.pay(self.make_invoice(Decimal('10000')))
        self.client.force_login(self.me)
        r = self.client.get(reverse('crm:client_account'))
        self.assertEqual([x.pk for x in r.context['payments']], [p.pk])
        self.assertContains(r, reverse('crm:client_receipt_pdf', args=[p.pk]))
        pdf = self.client.get(reverse('crm:client_receipt_pdf', args=[p.pk]) + '?download=1')
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf['Content-Type'], 'application/pdf')
        self.assertIn('attachment', pdf['Content-Disposition'])

    def test_another_customer_cannot_get_the_receipt(self):
        p = self.pay(self.make_invoice(Decimal('10000')))
        self.client.force_login(self.them)
        self.assertEqual(self.client.get(reverse('crm:client_receipt_pdf', args=[p.pk])).status_code, 404)


class ClientInvoiceDetailTests(PortalCase):
    pay = ClientReceiptTests.pay

    def test_the_invoice_page_shows_items_totals_and_its_receipts(self):
        inv = self.make_invoice(Decimal('10000'))
        p = self.pay(inv)
        inv.refresh_from_db()
        self.client.force_login(self.me)
        r = self.client.get(reverse('crm:client_invoice', args=[inv.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual([a.payment_id for a in r.context['receipts']], [p.pk])
        self.assertContains(r, inv.lines.first().description)
        self.assertContains(r, reverse('crm:client_invoice_pdf', args=[inv.pk]) + '?download=1')
        self.assertContains(r, reverse('crm:client_receipt_pdf', args=[p.pk]) + '?download=1')
        self.assertContains(r, 'UTR-PORTAL')
        self.assertContains(self.client.get(reverse('crm:client_account')), reverse('crm:client_invoice', args=[inv.pk]))

    def test_a_payment_being_checked_is_listed_without_a_receipt(self):
        inv = self.make_invoice(Decimal('10000'))
        p = self.pay(inv, verify=False)
        self.client.force_login(self.me)
        r = self.client.get(reverse('crm:client_invoice', args=[inv.pk]))
        self.assertEqual(r.context['receipts'], [])
        self.assertEqual([x.pk for x in r.context['checking']], [p.pk])
        self.assertNotContains(r, reverse('crm:client_receipt_pdf', args=[p.pk]))

    def test_no_one_else_sees_the_invoice_page(self):
        inv = self.make_invoice(Decimal('10000'))
        draft = self.make_invoice(Decimal('5000'), issue=False)
        self.client.force_login(self.them)
        self.assertEqual(self.client.get(reverse('crm:client_invoice', args=[inv.pk])).status_code, 404)
        self.client.force_login(self.me)
        self.assertEqual(self.client.get(reverse('crm:client_invoice', args=[draft.pk])).status_code, 404)
        self.client.force_login(self.u['owner'])
        self.assertEqual(self.client.get(reverse('crm:client_invoice', args=[inv.pk])).status_code, 404)
