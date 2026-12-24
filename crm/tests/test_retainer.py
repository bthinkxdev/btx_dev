"""Retainer stability: no period billed twice, payment visible on every line, unpaid retainers warned and held only by a decision,
problems kept as exceptions until they clear, and cash kept apart from contracted value."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core import mail as django_mail
from django.urls import reverse

from crm.core import approvals, integrity, india, ops
from crm.models import (ApprovalRequest, BillingSchedule, CompanySettings, Contract, ContractLine, Deliverable, DeliveryPlan, Invoice, Notification,
                        OperationalException, Payment, PaymentAllocation)
from crm.modules.contracts import retainer
from crm.modules.contracts import services as cs
from crm.modules.deliverables import services as ds

from .test_deliverables import DeliverableCase


class RetainerCase(DeliverableCase):
    def setUp(self):
        super().setUp()
        self.mgr, self.owner = self.u['manager'], self.u['owner']

    def bill_first(self, c, issue=True):
        row = BillingSchedule.objects.filter(contract_line__contract=c, status='scheduled').order_by('period_start').first()
        inv = cs.invoice_for_row(row, self.mgr, issue=issue)
        row.refresh_from_db()
        return row, inv

    def overdue_by(self, inv, days):
        Invoice.objects.filter(pk=inv.pk).update(invoice_date=self.today - timedelta(days=days + 15), due_date=self.today - timedelta(days=days))
        inv.refresh_from_db()

    def policy(self, **kw):
        s = CompanySettings.get()
        for k, v in kw.items():
            setattr(s, f'retainer_{k}', v)
        s.save()

    def rows(self, c):
        return list(BillingSchedule.objects.filter(contract_line__contract=c).order_by('period_start'))


# =========================================================== an amendment never bills the same days twice

class AmendmentTests(RetainerCase):
    def test_a_version_cannot_start_inside_an_invoiced_period_and_the_error_names_a_safe_date(self):
        c = self.contract()
        row, inv = self.bill_first(c)
        safe = row.period_end + timedelta(days=1)
        with self.assertRaises(cs.ContractError) as cm:
            cs.amend(c, self.mgr, effective_from=self.today + timedelta(days=10), reason='Price change from next cycle')
        text = ' '.join(cm.exception.messages)
        self.assertIn('already invoiced', text)
        self.assertIn(inv.display_number, text)
        self.assertIn(f'{safe:%d %b %Y}', text)                                 # it says which date will work
        self.assertEqual(retainer.safe_dates(c, self.today + timedelta(days=10))[0], safe)
        self.assertFalse(Contract.objects.filter(previous=c).exists())          # nothing was created

    def test_a_version_cannot_start_on_the_first_day_of_a_period_that_is_already_invoiced_either(self):
        c = self.contract()
        row, _ = self.bill_first(c)
        with self.assertRaises(cs.ContractError):
            cs.amend(c, self.mgr, effective_from=row.period_start, reason='Change from the very first day')       # that period is billed on the old version
        with self.assertRaises(cs.ContractError):
            cs.amend(c, self.mgr, effective_from=row.period_end, reason='Change from the last day of the period')
        ok = cs.amend(c, self.mgr, effective_from=row.period_end + timedelta(days=1), reason='Change from the next period')
        self.assertEqual(ok.effective_from, row.period_end + timedelta(days=1))

    def test_with_several_periods_already_invoiced_the_safe_date_is_after_the_last_one(self):
        c = self.contract()
        first, _ = self.bill_first(c)
        second = self.rows(c)[1]
        cs.invoice_for_row(second, self.mgr, issue=True)
        second.refresh_from_db()
        with self.assertRaises(cs.ContractError) as cm:
            cs.amend(c, self.mgr, effective_from=first.period_end + timedelta(days=3), reason='Change during the first period')
        self.assertIn(f'{second.period_end + timedelta(days=1):%d %b %Y}', ' '.join(cm.exception.messages))
        self.assertEqual(retainer.safe_dates(c, self.today)[0], second.period_end + timedelta(days=1))

    def test_starting_on_the_period_boundary_leaves_no_gap_and_no_overlap(self):
        c = self.contract()
        row, _ = self.bill_first(c)
        boundary = row.period_end + timedelta(days=1)
        new = cs.amend(c, self.mgr, effective_from=boundary, reason='Price change from the next cycle')
        ContractLine.objects.filter(contract=new).update(unit_price=Decimal('15000'))
        cs.activate(new, self.mgr)
        live = [r for r in BillingSchedule.objects.filter(contract_line__contract__number=c.number).exclude(status='skipped').order_by('period_start')]
        self.assertEqual(live[0].pk, row.pk)                                     # the invoiced period stays on the old version
        self.assertEqual(live[1].period_start, boundary)                         # the new version starts the day after
        for a, b in zip(live, live[1:]):
            self.assertEqual(b.period_start, a.period_end + timedelta(days=1), (a.period_start, a.period_end, b.period_start))
        self.assertEqual(live[1].amount, Decimal('15000.00'))
        self.assertEqual(retainer.find_overlaps(), [])

    def test_a_not_yet_invoiced_period_that_straddles_the_date_is_cut_and_pro_rated(self):
        c = self.contract()
        self.bill_first(c)
        second = self.rows(c)[1]
        eff = second.period_start + timedelta(days=10)
        whole = (second.period_end - second.period_start).days + 1
        new = cs.amend(c, self.mgr, effective_from=eff, reason='Mid-cycle change agreed with the client')
        cs.activate(new, self.mgr)
        second.refresh_from_db()
        self.assertEqual((second.status, second.period_end), ('scheduled', eff - timedelta(days=1)))
        self.assertEqual(second.amount, (Decimal('12000') * Decimal(10) / Decimal(whole)).quantize(Decimal('0.01')))
        first_new = BillingSchedule.objects.filter(contract_line__contract=new).order_by('period_start').first()
        self.assertEqual(first_new.period_start, eff)                            # the new version bills from the date, with no gap
        live = [r for r in BillingSchedule.objects.filter(contract_line__contract__number=c.number).exclude(status='skipped').order_by('period_start')]
        for a, b in zip(live, live[1:]):
            self.assertEqual(b.period_start, a.period_end + timedelta(days=1))

    def test_activation_checks_again_because_an_invoice_may_have_been_created_since(self):
        c = self.contract()
        row, _ = self.bill_first(c)
        boundary = row.period_end + timedelta(days=1)
        new = cs.amend(c, self.mgr, effective_from=boundary, reason='Price change from the next cycle')
        Contract.objects.filter(pk=new.pk).update(effective_from=self.today + timedelta(days=10))     # as if the date was edited later
        new.refresh_from_db()
        self.assertTrue(retainer.amendment_blockers(new))
        self.assertTrue(any('already invoiced' in e for e in cs.validate_ready(new)))
        with self.assertRaises(cs.ContractError):
            cs.submit_or_activate(new, self.mgr)
        c.refresh_from_db()
        self.assertEqual(c.status, 'active')                                     # the old version is untouched

    def test_the_preview_says_what_activating_will_do_before_anyone_presses_it(self):
        c = self.contract()
        row, _ = self.bill_first(c)
        eff = row.period_end + timedelta(days=1)
        # The plan makes its items about a month ahead, so on some dates none fall after the change yet: add one that does.
        Deliverable.objects.create(plan=c.delivery_plan, client=c.client, title='Poster after the change', period=eff.replace(day=1),
                                   original_due_date=eff + timedelta(days=3), due_date=eff + timedelta(days=3), status='upcoming')
        new = cs.amend(c, self.mgr, effective_from=eff, reason='Price change from next cycle')
        ContractLine.objects.filter(contract=new).update(unit_price=Decimal('15000'))
        p = retainer.amendment_preview(new)
        self.assertEqual((p['kept'], len(p['skip']), p['blocked']), (1, 11, []))
        self.assertEqual(p['skip_total'], Decimal('12000.00') * 11)
        self.assertTrue(any(ch.startswith('Changed:') for ch in p['changes']))
        self.assertGreater(p['deliverables_cancelled'], 0)
        self.login('owner')
        html = self.client.get(reverse('crm:contract_detail', args=[new.pk])).content.decode()
        self.assertIn('What activating this version will do', html)
        self.assertIn('stay exactly as billed on version 1', html)

    def test_the_amend_form_suggests_the_next_safe_start_dates(self):
        c = self.contract()
        row, _ = self.bill_first(c)
        self.login('owner')
        html = self.client.get(reverse('crm:contract_detail', args=[c.pk])).content.decode()
        self.assertIn('Safe start dates', html)
        self.assertIn(f'{row.period_end + timedelta(days=1):%d %b %Y}', html)

    def test_renewal_still_starts_the_day_after_and_never_conflicts(self):
        c = self.contract(months=3)
        self.bill_first(c)
        new = cs.renew(c, self.mgr, new_end=india.add_months(c.end_date, 12))
        self.assertEqual(new.start_date, c.end_date + timedelta(days=1))
        self.assertEqual(retainer.find_overlaps(), [])


# =========================================================== a second invoice can never cover the same days

class OverlapGuardTests(RetainerCase):
    def overlapping_row(self, c, row):
        ln = row.contract_line
        return BillingSchedule.objects.create(contract_line=ln, period_start=row.period_start + timedelta(days=5), period_end=row.period_end + timedelta(days=5),
                                              invoice_date=self.today, amount=Decimal('12000'), status='scheduled')

    def test_an_invoice_is_refused_when_it_would_overlap_one_already_issued(self):
        c = self.contract()
        row, inv = self.bill_first(c)
        clash = self.overlapping_row(c, row)
        with self.assertRaises(cs.ContractError):
            cs.invoice_for_row(clash, self.mgr)
        clash.refresh_from_db()
        self.assertEqual(clash.status, 'failed')
        self.assertIn('Overlaps an invoiced period', clash.error)
        self.assertEqual(Invoice.objects.filter(contract=c).count(), 1)         # nothing was billed twice

    def test_the_daily_job_turns_the_refusal_into_a_visible_exception(self):
        c = self.contract()
        row, _ = self.bill_first(c)
        clash = self.overlapping_row(c, row)
        cs.generate_recurring_invoices()
        e = OperationalException.objects.get(key=f'billing-failed:{clash.pk}')
        self.assertEqual((e.status, e.severity, e.kind, e.contract_id), ('open', 'critical', 'billing_failed', c.pk))
        self.assertTrue(Notification.objects.filter(user=self.mgr, event_type='ops_exception').exists())
        self.assertEqual(cs.generate_recurring_invoices(), 0)
        self.assertEqual(OperationalException.objects.filter(key=e.key).count(), 1)

    def test_two_invoiced_periods_that_share_days_are_found_and_named(self):
        c = self.contract()
        row, _ = self.bill_first(c)
        clash = self.overlapping_row(c, row)
        BillingSchedule.objects.filter(pk=clash.pk).update(status='generated')
        pairs = retainer.find_overlaps()
        self.assertEqual(len(pairs), 1)
        res = integrity.check_billing_overlaps()
        self.assertFalse(res['ok'])
        self.assertIn('invoiced', res['items'][0])
        self.assertIn(integrity.check_billing_overlaps, integrity.CHECKS)
        retainer.reconcile_exceptions()
        self.assertTrue(OperationalException.objects.filter(kind='billing_overlap', status='open', severity='critical').exists())
        BillingSchedule.objects.filter(pk=clash.pk).update(status='skipped')                  # corrected
        retainer.reconcile_exceptions()
        self.assertFalse(OperationalException.objects.filter(kind='billing_overlap', status='open').exists())

    def test_a_failed_row_can_be_retried_and_the_exception_closes(self):
        c = self.contract()
        row = BillingSchedule.objects.filter(contract_line__contract=c, status='scheduled').order_by('period_start').first()
        with mock.patch('crm.modules.billing.services.prefill', side_effect=RuntimeError('numbering is down')):
            cs.generate_recurring_invoices()
        row.refresh_from_db()
        self.assertEqual(row.status, 'failed')
        self.assertTrue(OperationalException.objects.filter(key=f'billing-failed:{row.pk}', status='open').exists())
        cs.retry_row(row, self.mgr)
        self.assertEqual(OperationalException.objects.get(key=f'billing-failed:{row.pk}').status, 'resolved')


# =========================================================== is each retainer line paid?

class PaymentVisibilityTests(RetainerCase):
    def test_the_payment_state_follows_the_invoice_from_draft_to_paid(self):
        c = self.contract()
        row = self.rows(c)[0]
        self.assertEqual(retainer.payment_state(row)['key'], 'to_bill')
        self.assertEqual(retainer.payment_state(self.rows(c)[1])['key'], 'not_billed')
        row, inv = self.bill_first(c, issue=False)
        self.assertEqual(retainer.payment_state(row)['key'], 'draft')
        Invoice.objects.filter(pk=inv.pk).update(status='issued', balance=inv.grand_total, due_date=self.today + timedelta(days=15))
        row = BillingSchedule.objects.get(pk=row.pk)
        st = retainer.payment_state(row)
        self.assertEqual((st['key'], st['tone']), ('unpaid', 'blue'))
        self.overdue_by(inv, 9)
        row = BillingSchedule.objects.get(pk=row.pk)
        st = retainer.payment_state(row)
        self.assertEqual((st['key'], st['days_overdue'], st['tone']), ('overdue', 9, 'red'))
        self.assertEqual(st['label'], 'Overdue 9 days')
        Invoice.objects.filter(pk=inv.pk).update(status='partially_paid', balance=inv.grand_total / 2)
        row = BillingSchedule.objects.get(pk=row.pk)
        self.assertEqual(retainer.payment_state(row)['key'], 'overdue')          # part paid but still late
        Invoice.objects.filter(pk=inv.pk).update(status='paid', balance=Decimal('0'))
        self.assertEqual(retainer.payment_state(BillingSchedule.objects.get(pk=row.pk))['key'], 'paid')

    def test_each_line_shows_this_period_how_far_paid_up_and_what_is_owed(self):
        c = self.contract()
        row, inv = self.bill_first(c)
        ls = retainer.line_status(c)[0]
        self.assertEqual((ls['overall'], ls['paid_through']), ('unpaid', None))
        self.assertEqual(ls['next_invoice'].period_start, row.period_end + timedelta(days=1))
        self.overdue_by(inv, 12)
        ls = retainer.line_status(c)[0]
        self.assertEqual((ls['overall'], ls['overdue_days'], ls['overdue_amount']), ('overdue', 12, inv.balance))
        Invoice.objects.filter(pk=inv.pk).update(status='paid', balance=Decimal('0'))
        ls = retainer.line_status(c)[0]
        self.assertEqual((ls['overall'], ls['paid_through'], ls['overdue_amount']), ('paid_up', row.period_end, Decimal('0')))

    def test_the_pages_show_it(self):
        c = self.contract()
        row, inv = self.bill_first(c)
        self.overdue_by(inv, 12)
        self.login('owner')
        html = self.client.get(reverse('crm:contract_detail', args=[c.pk])).content.decode()
        for needle in ('Billing and payment by line', 'Overdue 12 days', '12 days late', 'invoice overdue', 'Billing periods follow the contract start date'):
            self.assertIn(needle, html, needle)
        page = self.client.get(reverse('crm:billing_schedule') + '?status=overdue').content.decode()
        self.assertIn('Overdue 12 days', page)
        self.assertIn(inv.display_number, page)
        self.assertNotIn('Not billed yet', page)                                       # only the overdue ones
        self.assertIn('Payment', self.client.get(reverse('crm:billing_schedule')).content.decode())
        listing = self.client.get(reverse('crm:contract_list') + '?quick=overdue').content.decode()
        self.assertIn(c.number, listing)
        self.assertIn('Overdue recurring', listing)
        self.assertNotIn(c.number, self.client.get(reverse('crm:contract_list') + '?quick=held').content.decode())


# =========================================================== cash is never confused with contracted value

class MetricsTests(RetainerCase):
    def pay(self, inv, amount):
        p = Payment.objects.create(client=inv.client, amount=amount, payment_date=self.today, status='verified')
        PaymentAllocation.objects.create(payment=p, invoice=inv, amount=amount, tds_amount=Decimal('0'))
        return p

    def test_contracted_billed_collected_overdue_and_at_risk_are_kept_apart(self):
        c = self.contract()
        m = retainer.recurring_metrics()
        self.assertEqual((m['mrr'], m['invoiced'], m['collected'], m['overdue_balance'], m['mrr_at_risk']), (Decimal('12000.00'), 0, 0, 0, 0))
        row, inv = self.bill_first(c)
        m = retainer.recurring_metrics()
        self.assertEqual(m['invoiced'], inv.taxable_total)                                # billed, excluding GST
        self.assertEqual(m['collected'], 0)                                               # an unpaid invoice is never collected revenue
        self.assertEqual(m['overdue_balance'], 0)
        self.overdue_by(inv, 3)
        m = retainer.recurring_metrics()
        self.assertEqual((m['overdue_balance'], m['overdue_count'], m['mrr_at_risk']), (inv.balance, 1, 0))     # late, but inside the warning period
        self.overdue_by(inv, 8)
        m = retainer.recurring_metrics()
        self.assertEqual((m['mrr_at_risk'], m['at_risk_percent']), (Decimal('12000.00'), 100))
        self.pay(inv, Decimal('5000'))
        m = retainer.recurring_metrics()
        self.assertEqual(m['collected'], Decimal('5000.00'))
        self.assertEqual(m['mrr'], Decimal('12000.00'))                                   # contracted value does not move with cash

    def test_a_non_recurring_invoice_is_not_counted_as_recurring_revenue(self):
        c = self.contract()
        row, inv = self.bill_first(c)
        Invoice.objects.filter(pk=inv.pk).update(billing_schedule=None)
        self.assertEqual(retainer.recurring_metrics()['invoiced'], 0)

    def test_the_owner_dashboard_and_the_contract_list_show_the_cash_picture(self):
        c = self.contract()
        row, inv = self.bill_first(c)
        self.overdue_by(inv, 10)
        self.login('owner')
        listing = self.client.get(reverse('crm:contract_list')).content.decode()
        for needle in ('Contracted MRR', 'Collected this month', 'Overdue recurring', 'MRR at risk'):
            self.assertIn(needle, listing, needle)
        dash = self.client.get(reverse('crm:dashboard_owner')).content.decode()
        for needle in ('Recurring revenue collected', 'Overdue retainer invoices', 'MRR at risk'):
            self.assertIn(needle, dash, needle)


# =========================================================== not paying: warn, notice, then a decision

class OverduePolicyTests(RetainerCase):
    def setUp(self):
        super().setUp()
        self.policy(warn_after_days=7, hold_after_days=30, hold_mode='approval', hold_notice_days=7)
        self.c = self.contract()
        self.row, self.inv = self.bill_first(self.c)

    def run_policy(self, days):
        self.overdue_by(self.inv, days)
        return retainer.overdue_policy(self.today)

    def test_nothing_happens_while_the_invoice_is_not_late_enough(self):
        self.assertEqual(self.run_policy(3), 0)
        self.assertFalse(OperationalException.objects.exists())
        self.assertFalse(ApprovalRequest.objects.filter(kind='contract_hold').exists())

    def test_a_warning_goes_to_the_owner_and_stays_visible_as_an_exception(self):
        self.assertGreater(self.run_policy(8), 0)
        e = OperationalException.objects.get(kind='retainer_overdue')
        self.assertEqual((e.status, e.contract_id, e.severity), ('open', self.c.pk, 'warning'))
        self.assertIn('8 days', e.title)
        self.assertTrue(Notification.objects.filter(user=self.mgr, event_type='retainer_overdue').exists())
        self.c.refresh_from_db()
        self.assertEqual((self.c.status, self.c.overdue_notice_level), ('active', 1))
        self.run_policy(8)
        self.assertEqual(OperationalException.objects.filter(kind='retainer_overdue').count(), 1)
        self.assertEqual(Notification.objects.filter(user=self.mgr, event_type='retainer_overdue').count(), 1)     # same week: told once

    def test_the_client_is_told_in_writing_before_any_hold_and_only_once(self):
        from crm.models import DeliveryLog
        self.run_policy(24)
        notices = list(DeliveryLog.objects.filter(template_code='retainer_hold_notice'))
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].recipient, 'anu@example.test')
        self.assertIn(self.inv.display_number, notices[0].body)
        self.assertIn('Unless it is paid', notices[0].body)
        self.run_policy(25)
        self.assertEqual(DeliveryLog.objects.filter(template_code='retainer_hold_notice').count(), 1)
        self.c.refresh_from_db()
        self.assertEqual((self.c.status, self.c.overdue_notice_level), ('active', 2))

    def test_after_the_grace_period_a_manager_is_asked_to_decide_and_nothing_is_held_yet(self):
        self.run_policy(31)
        req = ApprovalRequest.objects.get(kind='contract_hold')
        self.assertEqual((req.status, req.required_level, req.requested_by_id), ('pending', 'manager', self.mgr.pk))
        e = OperationalException.objects.get(kind='retainer_hold')
        self.assertEqual((e.severity, e.status), ('critical', 'open'))
        self.c.refresh_from_db()
        self.assertEqual((self.c.status, self.c.overdue_notice_level), ('active', 3))      # still serving the client
        self.run_policy(32)
        self.assertEqual(ApprovalRequest.objects.filter(kind='contract_hold').count(), 1)
        self.assertEqual(OperationalException.objects.filter(kind='retainer_hold').count(), 1)

    def test_approving_the_hold_suspends_the_contract_and_pauses_the_plan(self):
        self.run_policy(31)
        req = ApprovalRequest.objects.get(kind='contract_hold')
        with self.assertRaises(approvals.ApprovalError):
            approvals.approve(req, self.mgr)                                          # the requester cannot approve their own request
        approvals.approve(req, self.owner)
        self.c.refresh_from_db()
        self.assertEqual((self.c.status, self.c.suspended_by_policy), ('suspended', True))
        self.assertIn('Unpaid retainer', self.c.suspended_reason)
        self.assertEqual(DeliveryPlan.objects.get(contract=self.c).status, 'paused')
        self.assertEqual(OperationalException.objects.get(kind='retainer_hold').status, 'resolved')

    def test_rejecting_the_hold_keeps_the_service_and_does_not_ask_again_tomorrow(self):
        self.run_policy(31)
        req = ApprovalRequest.objects.get(kind='contract_hold')
        approvals.reject(req, self.owner, 'The client has promised payment on Friday')
        self.c.refresh_from_db()
        self.assertEqual(self.c.status, 'active')
        self.run_policy(32)
        self.assertEqual(ApprovalRequest.objects.filter(kind='contract_hold').count(), 1)

    def test_automatic_mode_holds_at_the_threshold_with_a_full_record(self):
        self.policy(hold_mode='automatic')
        self.run_policy(31)
        self.c.refresh_from_db()
        self.assertEqual((self.c.status, self.c.suspended_by_policy), ('suspended', True))
        self.assertFalse(ApprovalRequest.objects.filter(kind='contract_hold').exists())
        from crm.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(action='contract.suspended', object_id=str(self.c.pk)).exists())
        self.assertTrue(Notification.objects.filter(user=self.mgr, event_type='retainer_hold', level='critical').exists())

    def test_the_hold_is_never_proposed_when_the_company_has_not_asked_for_it(self):
        self.policy(hold_after_days=0)
        self.run_policy(90)
        self.assertFalse(ApprovalRequest.objects.filter(kind='contract_hold').exists())
        self.assertTrue(OperationalException.objects.filter(kind='retainer_overdue', status='open').exists())      # the warning still goes out

    def test_exempt_contracts_disputed_invoices_and_promises_are_never_held(self):
        Contract.objects.filter(pk=self.c.pk).update(hold_exempt=True)
        self.run_policy(45)
        self.assertFalse(ApprovalRequest.objects.filter(kind='contract_hold').exists())
        self.assertTrue(OperationalException.objects.filter(kind='retainer_overdue').exists())
        Contract.objects.filter(pk=self.c.pk).update(hold_exempt=False, overdue_notice_level=0)
        Invoice.objects.filter(pk=self.inv.pk).update(disputed=True)
        self.run_policy(45)
        self.assertFalse(ApprovalRequest.objects.filter(kind='contract_hold').exists())
        Invoice.objects.filter(pk=self.inv.pk).update(disputed=False, promise_date=self.today + timedelta(days=2))
        self.run_policy(45)
        self.assertFalse(ApprovalRequest.objects.filter(kind='contract_hold').exists())
        Invoice.objects.filter(pk=self.inv.pk).update(promise_date=None)
        self.client_obj.__class__.objects.filter(pk=self.client_obj.pk).update(dunning_paused=True)
        self.run_policy(45)
        self.assertFalse(ApprovalRequest.objects.filter(kind='contract_hold').exists())
        self.client_obj.__class__.objects.filter(pk=self.client_obj.pk).update(dunning_paused=False)
        self.run_policy(45)
        self.assertTrue(ApprovalRequest.objects.filter(kind='contract_hold').exists())

    def test_paying_closes_everything_and_resets_the_steps(self):
        self.run_policy(31)
        Invoice.objects.filter(pk=self.inv.pk).update(status='paid', balance=Decimal('0'))
        retainer.overdue_policy(self.today)
        self.c.refresh_from_db()
        self.assertEqual(self.c.overdue_notice_level, 0)
        self.assertFalse(OperationalException.objects.filter(status='open', kind__in=['retainer_overdue', 'retainer_hold']).exists())

    def test_a_held_retainer_that_has_paid_up_asks_to_be_resumed(self):
        self.policy(hold_mode='automatic')
        self.run_policy(31)
        Invoice.objects.filter(pk=self.inv.pk).update(status='paid', balance=Decimal('0'))
        retainer.overdue_policy(self.today)
        e = OperationalException.objects.get(kind='retainer_resume')
        self.assertEqual((e.status, e.contract_id), ('open', self.c.pk))
        self.c.refresh_from_db()
        self.assertEqual(self.c.status, 'suspended')                                      # a person decides, nothing resumes by itself
        cs.resume(self.c, self.mgr)
        self.c.refresh_from_db()
        self.assertEqual((self.c.status, self.c.suspended_by_policy, self.c.overdue_notice_level), ('active', False, 0))
        self.assertEqual(OperationalException.objects.get(kind='retainer_resume').status, 'resolved')
        self.assertEqual(DeliveryPlan.objects.get(contract=self.c).status, 'active')

    def test_a_manual_suspension_is_not_treated_as_a_policy_hold(self):
        cs.suspend(self.c, self.mgr, 'Client asked for a pause for two months')
        self.c.refresh_from_db()
        self.assertFalse(self.c.suspended_by_policy)
        retainer.overdue_policy(self.today)
        self.assertFalse(OperationalException.objects.filter(kind='retainer_resume').exists())

    def test_the_policy_settings_are_on_the_policy_page_and_validated(self):
        self.login('owner')
        html = self.client.get(reverse('crm:settings_policy')).content.decode()
        for needle in ('Retainers that are not paid', 'Warn after days overdue', 'Propose a hold after days overdue', 'Tell the client this many days before'):
            self.assertIn(needle, html, needle)
        from crm.modules.administration.forms import PolicyForm
        self.assertIn('retainer_hold_mode', PolicyForm.Meta.fields)

    def test_the_daily_jobs_run(self):
        from crm.core import jobs
        for name in ('contracts.overdue_policy', 'contracts.exceptions'):
            self.assertEqual(jobs.run_job(name, force=True)['status'], 'succeeded', name)


# =========================================================== a problem stays in front of someone until it is fixed

class ExceptionTests(RetainerCase):
    def test_a_delivery_plan_that_could_not_be_made_is_an_exception_the_moment_the_contract_activates(self):
        with mock.patch.object(ds, 'create_plan', side_effect=RuntimeError('boom')):
            c = self.contract()
        self.assertEqual(c.status, 'active')                                                # activation is never blocked
        e = OperationalException.objects.get(kind='missing_plan', contract=c)
        self.assertEqual((e.status, e.owner_id), ('open', c.owner_id))
        self.assertIn('boom', e.detail)
        self.assertTrue(Notification.objects.filter(user=self.mgr, event_type='ops_exception').exists())
        ds.contract_activated(c, self.mgr)                                                  # the plan is built this time
        self.assertEqual(OperationalException.objects.get(pk=e.pk).status, 'resolved')
        self.assertTrue(DeliveryPlan.objects.filter(contract=c).exists())

    def test_the_nightly_reconcile_finds_a_missing_plan_and_closes_it_when_it_exists(self):
        with mock.patch.object(ds, 'create_plan', return_value=None):
            c = self.contract()
        self.assertTrue(OperationalException.objects.filter(kind='missing_plan', status='open', contract=c).exists())
        retainer.reconcile_exceptions()
        self.assertEqual(OperationalException.objects.filter(kind='missing_plan', status='open').count(), 1)       # not listed twice
        ds.create_plan(c, self.mgr)
        retainer.reconcile_exceptions()
        self.assertFalse(OperationalException.objects.filter(kind='missing_plan', status='open').exists())

    def test_a_plan_with_nothing_switched_on_is_an_exception_until_something_is(self):
        c = self.contract()
        plan = DeliveryPlan.objects.get(contract=c)
        plan.items.update(is_paused=True)
        retainer.reconcile_exceptions()
        self.assertTrue(OperationalException.objects.filter(kind='empty_plan', status='open', contract=c).exists())
        plan.items.update(is_paused=False)
        retainer.reconcile_exceptions()
        self.assertFalse(OperationalException.objects.filter(kind='empty_plan', status='open').exists())

    def test_one_open_exception_per_key_and_dismissing_needs_a_reason(self):
        c = self.contract()
        a, made = ops.raise_open('missing_plan', 'k1', title='First wording', contract=c, owner=self.mgr)
        b, again = ops.raise_open('missing_plan', 'k1', title='Better wording', contract=c, owner=self.mgr, severity='critical')
        self.assertEqual((made, again, a.pk == b.pk), (True, False, True))
        b.refresh_from_db()
        self.assertEqual((b.title, b.severity), ('Better wording', 'critical'))
        with self.assertRaises(Exception):
            ops.dismiss(b, self.owner, 'too short')
        ops.dismiss(b, self.owner, 'The client does not need a plan this quarter')
        self.assertEqual(OperationalException.objects.get(pk=b.pk).status, 'dismissed')
        c2, made2 = ops.raise_open('missing_plan', 'k1', title='Back again', contract=c, owner=self.mgr)
        self.assertTrue(made2)                                                              # a dismissed problem returns if found again

    def test_the_exceptions_page_lists_filters_and_dismisses(self):
        with mock.patch.object(ds, 'create_plan', side_effect=RuntimeError('boom')):
            c = self.contract()
        e = OperationalException.objects.get(kind='missing_plan')
        self.login('owner')
        html = self.client.get(reverse('crm:exception_list')).content.decode()
        self.assertIn('No delivery plan', html)
        self.assertIn('Open contract', html)
        self.assertIn('Exceptions to fix', self.client.get(reverse('crm:contract_list')).content.decode())      # in the menu
        banner = self.client.get(reverse('crm:contract_detail', args=[c.pk])).content.decode()
        self.assertIn('No delivery plan for', banner)
        r = self.client.post(reverse('crm:exception_dismiss', args=[e.pk]), {'reason': 'short'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(OperationalException.objects.get(pk=e.pk).status, 'open')
        self.client.post(reverse('crm:exception_dismiss', args=[e.pk]), {'reason': 'The client will send their own plan'})
        self.assertEqual(OperationalException.objects.get(pk=e.pk).status, 'dismissed')
        self.assertIn('Dismissed', self.client.get(reverse('crm:exception_list') + '?show=closed').content.decode() or 'Dismissed')

    def test_only_people_who_can_approve_may_dismiss_and_others_see_only_their_own(self):
        with mock.patch.object(ds, 'create_plan', side_effect=RuntimeError('boom')):
            c = self.contract()
        e = OperationalException.objects.get(kind='missing_plan')
        self.login('sales_b')
        self.assertEqual(self.client.post(reverse('crm:exception_dismiss', args=[e.pk]), {'reason': 'I would like it gone please'}).status_code, 403)
        self.assertNotIn('No delivery plan', self.client.get(reverse('crm:exception_list')).content.decode())      # not their client
        self.login('finance')
        self.assertIn(self.client.get(reverse('crm:exception_list')).status_code, (200, 403))
        self.assertEqual(OperationalException.objects.get(pk=e.pk).status, 'open')


# =========================================================== billing months and delivery months, side by side

class PeriodViewTests(RetainerCase):
    def test_a_client_report_shows_the_billing_period_next_to_the_delivery_month(self):
        c = self.contract(start=self.today.replace(day=10) if self.today.day >= 10 else self.today)
        row, inv = self.bill_first(c)
        periods = retainer.billing_periods_in(self.client_obj, self.today.replace(day=1))
        self.assertEqual(periods[0]['start'], row.period_start)
        self.assertEqual(periods[0]['invoice'].pk, inv.pk)
        self.login('sales')
        html = self.client.get(reverse('crm:client_deliverables', args=[self.client_obj.pk])).content.decode()
        self.assertIn('Billing periods', html)
        self.assertIn('follow the contract start date', html)
        self.assertIn(inv.display_number, html)
        from crm.modules.deliverables.views import _summary_text
        text = _summary_text(self.client_obj, self.today.replace(day=1), ds.month_summary(self.client_obj, self.today.replace(day=1)))
        self.assertIn('Your billing periods are different from calendar months', text)
