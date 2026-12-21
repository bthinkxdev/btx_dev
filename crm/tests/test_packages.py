"""The Digital Growth Partner packages: standard checklists, the month checklist page, one-month versus permanent changes, and the
package autofill and GST switch on the contract form."""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.urls import reverse

from crm.core import india, permissions
from crm.models import Client, Contract, ContractLine, Deliverable, DeliveryPlan, PlanItem, Role, Service, UserProfile
from crm.modules.contracts import services as cs
from crm.modules.contracts.forms import ContractLineForm
from crm.modules.contracts.services import service_defaults
from crm.modules.deliverables import packages
from crm.modules.deliverables import services as ds

from .base import PASSWORD, CrmTestCase


class PackageCase(CrmTestCase):
    def setUp(self):
        super().setUp()
        self.today = india.today()
        packages.install()

    def activate(self, code='dgp-starter', client=None):
        client = client or self.client_obj
        svc = Service.objects.get(code=code)
        c = Contract.objects.create(client=client, owner=self.u['manager'], title=svc.name, start_date=self.today,
                                    end_date=india.add_months(self.today, 6) - timedelta(days=1))
        ContractLine.objects.create(contract=c, service=svc, description=svc.name, unit_price=svc.default_price, billing_model='monthly',
                                    start_date=self.today, sac_code='998361', taxability='out_of_scope', tax_rate=Decimal('0'))
        c = cs.activate(c, self.u['manager'])
        return DeliveryPlan.objects.get(contract=c)

    def month_of(self, plan):
        return Deliverable.objects.filter(plan=plan).order_by('due_date').first().period


class InstallTests(PackageCase):
    def test_three_packages_exist_with_monthly_billing_and_gst_extra(self):
        rows = {s.code: s for s in Service.objects.filter(code__startswith='dgp-')}
        self.assertEqual(set(rows), {'dgp-starter', 'dgp-growth', 'dgp-business'})
        self.assertEqual([rows[c].default_price for c in ('dgp-starter', 'dgp-growth', 'dgp-business')],
                         [Decimal('14999'), Decimal('24999'), Decimal('39999')])
        for s in rows.values():
            self.assertEqual((s.billing_model, s.price_mode, s.taxability, s.tax_rate), ('monthly', 'exclusive', 'taxable', Decimal('18')))
            self.assertGreaterEqual(s.deliverable_items.count(), 10)

    def test_each_plan_promises_more_than_the_one_below(self):
        def qty(code, title):
            return Service.objects.get(code=code).deliverable_items.get(title=title).quantity
        self.assertEqual([qty(c, 'Social media creatives') for c in ('dgp-starter', 'dgp-growth', 'dgp-business')], [8, 12, 18])
        self.assertEqual([qty(c, 'Story adaptations') for c in ('dgp-starter', 'dgp-growth', 'dgp-business')], [8, 12, 18])
        self.assertFalse(Service.objects.get(code='dgp-starter').deliverable_items.filter(category='Reel or video').exists())
        self.assertEqual(Service.objects.get(code='dgp-growth').deliverable_items.get(category='Reel or video').quantity, 1)
        self.assertEqual(Service.objects.get(code='dgp-business').deliverable_items.get(category='Reel or video').quantity, 2)

    def test_every_line_has_a_schedule_so_nothing_starts_switched_off(self):
        for s in Service.objects.filter(code__startswith='dgp-'):
            for r in s.deliverable_items.all():
                item = PlanItem(frequency=r.frequency, weekdays=r.weekdays, month_days=r.month_days, start_date=self.today)
                self.assertFalse(item.needs_schedule, r.title)

    def test_running_it_again_adds_nothing_and_keeps_edits(self):
        row = Service.objects.get(code='dgp-growth').deliverable_items.get(title='Social media creatives')
        row.quantity = 15
        row.save()
        self.assertEqual(packages.install(), {'services': 0, 'checklists': 0, 'items': 0})
        row.refresh_from_db()
        self.assertEqual(row.quantity, 15)


class ChecklistTests(PackageCase):
    def test_a_contract_with_a_package_creates_the_checklist_for_the_clients_executive(self):
        plan = self.activate('dgp-growth')
        self.assertEqual(plan.items.count(), Service.objects.get(code='dgp-growth').deliverable_items.count())
        made = Deliverable.objects.filter(plan=plan)
        self.assertTrue(made.exists())
        self.assertEqual({d.assignee_id for d in made}, {self.u['sales'].pk})                    # the client's owner does the checklist
        self.assertTrue(plan.items.get(title='Social media creatives').auto_studio)               # creatives go to the Task Centre by themselves

    def test_an_executive_sees_only_their_own_clients_and_a_supervisor_sees_everyone(self):
        other = Client.objects.create(legal_name='Beta Traders Pvt Ltd', display_name='Beta Traders', owner=self.u['sales_b'], billing_state='32')
        mine, theirs = self.activate('dgp-starter'), self.activate('dgp-business', client=other)
        month = self.month_of(mine).isoformat()
        sup = get_user_model().objects.create_user('sup', 'sup@example.test', PASSWORD, first_name='Sup')
        UserProfile.objects.get_or_create(user=sup)[0].roles.set(Role.objects.filter(code='studio_supervisor'))
        permissions.clear_cache(sup)
        url = reverse('crm:deliverable_checklist') + f'?month={month}'

        self.login('sales')
        body = self.client.get(url).content.decode()
        self.assertIn('Acme', body)
        self.assertNotIn('Beta Traders', body)

        self.client.force_login(sup)
        body = self.client.get(url).content.decode()
        self.assertIn('Acme', body)
        self.assertIn('Beta Traders', body)

        self.login('owner')
        body = self.client.get(url).content.decode()
        self.assertIn('Acme', body)
        self.assertIn('Beta Traders', body)
        self.assertIn('Sales_b', body)                    # grouped under each executive

    def test_a_supervisor_can_look_at_one_executive_only(self):
        other = Client.objects.create(legal_name='Beta Traders Pvt Ltd', display_name='Beta Traders', owner=self.u['sales_b'], billing_state='32')
        plan = self.activate('dgp-starter')
        self.activate('dgp-starter', client=other)
        url = reverse('crm:deliverable_checklist') + f'?month={self.month_of(plan).isoformat()}&who={self.u["sales_b"].pk}'
        self.login('owner')
        body = self.client.get(url).content.decode()
        self.assertIn('Beta Traders', body)
        self.assertNotIn('Acme', body)

    def test_the_checklist_counts_units_delivered(self):
        plan = self.activate('dgp-starter')
        d = Deliverable.objects.filter(plan=plan, title='Social media creatives').order_by('due_date').first()
        ds.start(d.pk, self.u['sales'])
        ds.deliver(d.pk, self.u['sales'], note='all eight', done=8)
        self.login('sales')
        resp = self.client.get(reverse('crm:deliverable_checklist') + f'?month={d.period.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total']['done'], 8)
        self.assertGreater(resp.context['total']['promised'], 8)

    def test_a_designer_without_the_module_is_still_refused(self):
        self.login('dev')
        self.assertEqual(self.client.get(reverse('crm:deliverable_checklist')).status_code, 403)

    def test_the_menu_points_at_the_checklist(self):
        self.login('sales')
        resp = self.client.get(reverse('crm:deliverable_mine'))
        self.assertContains(resp, reverse('crm:deliverable_checklist'))


class MonthOrPermanentTests(PackageCase):
    def last_day(self):
        return date(self.today.year, self.today.month, calendar.monthrange(self.today.year, self.today.month)[1])

    def post_item(self, plan, **extra):
        data = {'title': 'Extra festival banner', 'category': 'Poster', 'frequency': 'monthly', 'month_days': '31', 'due_time': '18:00',
                'quantity': '2', 'handled_by': 'Design team', 'scope': 'month', 'month': self.today.replace(day=1).isoformat(),
                'start_date': self.today.isoformat()}
        data.update(extra)
        self.login('owner')
        return self.client.post(reverse('crm:plan_item_create', args=[plan.pk]), data)

    def test_an_item_added_for_this_month_only_does_not_come_back(self):
        plan = self.activate('dgp-starter')
        resp = self.post_item(plan)
        self.assertEqual(resp.status_code, 302, getattr(resp, 'context', None) and resp.context['form'].errors)
        item = plan.items.get(title='Extra festival banner')
        self.assertTrue(item.one_month_only)
        self.assertEqual((item.start_date, item.end_date), (self.today.replace(day=1), self.last_day()))
        ds.generate(plan, upto=self.today + timedelta(days=400))
        self.assertEqual(list(Deliverable.objects.filter(plan_item=item).values_list('due_date', flat=True)), [self.last_day()])

    def test_an_item_added_every_month_keeps_coming_back(self):
        plan = self.activate('dgp-starter')
        resp = self.post_item(plan, scope='permanent', start_date=self.today.isoformat(), end_date='')
        self.assertEqual(resp.status_code, 302)
        item = plan.items.get(title='Extra festival banner')
        self.assertFalse(item.one_month_only)
        ds.generate(plan, upto=self.today + timedelta(days=100))
        self.assertGreaterEqual(Deliverable.objects.filter(plan_item=item).count(), 3)

    def test_this_month_only_is_refused_when_nothing_would_fall_due(self):
        plan = self.activate('dgp-starter')
        if self.today.day < 2:
            self.skipTest('Needs a day that has already passed this month.')
        resp = self.post_item(plan, month_days='1')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Nothing would fall due')

    def two_dates(self):
        """The fortnightly review falls on the 14th and 28th, so two of its dates are always inside the 30 days that get created."""
        plan = self.activate('dgp-business')
        item = plan.items.get(title='Fortnightly growth review')
        rows = list(Deliverable.objects.filter(plan_item=item).exclude(status='cancelled').order_by('due_date'))
        self.assertGreaterEqual(len(rows), 2)
        return plan, item, rows[0], rows[1]

    def test_editing_one_month_leaves_the_plan_and_the_other_dates_alone(self):
        plan, item, first, second = self.two_dates()
        ds.edit_instance(first.pk, self.u['owner'], title='Growth review (with the new offer)', quantity=2)
        item.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((item.title, item.quantity), ('Fortnightly growth review', 1))
        self.assertEqual((first.title, first.quantity, first.locked), ('Growth review (with the new offer)', 2, True))
        self.assertEqual((second.title, second.quantity), ('Fortnightly growth review', 1))
        # a later change to the plan reaches the untouched date but never rewrites the one that was edited by hand
        item.quantity = 3
        ds.save_item(plan, item, self.u['owner'], creating=False)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.quantity, 2)
        self.assertEqual(second.quantity, 3)

    def test_edit_cannot_go_below_what_is_already_done(self):
        plan = self.activate('dgp-starter')
        d = Deliverable.objects.filter(plan=plan, title='Social media creatives').order_by('due_date').first()
        ds.start(d.pk, self.u['sales'])
        ds.log_progress(d.pk, self.u['sales'], done=5)
        with self.assertRaises(ds.DeliverableError):
            ds.edit_instance(d.pk, self.u['owner'], title=d.title, quantity=3)

    def test_removing_for_this_month_keeps_the_plan_and_the_next_date(self):
        plan, item, first, second = self.two_dates()
        self.login('owner')
        resp = self.client.post(reverse('crm:deliverable_action', args=[first.pk, 'cancel']), {'reason': 'Not needed this month'})
        self.assertEqual(resp.status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual((first.status, second.status, item.is_removed), ('cancelled', 'upcoming', False))

    def test_edit_this_month_works_from_the_page(self):
        plan = self.activate('dgp-starter')
        d = Deliverable.objects.filter(plan=plan, title='Social media creatives').order_by('due_date').first()
        self.login('owner')
        resp = self.client.post(reverse('crm:deliverable_action', args=[d.pk, 'edit']),
                                {'title': 'Creatives', 'quantity': '6', 'category': 'Poster', 'handled_by': 'Design team'})
        self.assertEqual(resp.status_code, 302)
        d.refresh_from_db()
        self.assertEqual((d.title, d.quantity), ('Creatives', 6))
        self.assertContains(self.client.get(reverse('crm:deliverable_detail', args=[d.pk])), 'Edit this month')


class ContractFormTests(PackageCase):
    def data(self, **kw):
        base = {'service': Service.objects.get(code='dgp-starter').pk, 'description': 'Starter', 'quantity': '1', 'unit_price': '14999',
                'billing_model': 'monthly', 'start_date': self.today.isoformat(), 'taxability': 'taxable', 'tax_rate': '18', 'sac_code': '998361',
                'gst_set': '1'}
        base.update(kw)
        return base

    def test_gst_switched_on_charges_the_chosen_rate(self):
        f = ContractLineForm(self.data(gst_on='on', tax_rate='18'))
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual((f.cleaned_data['taxability'], f.cleaned_data['tax_rate']), ('taxable', Decimal('18')))

    def test_gst_switched_off_charges_no_gst(self):
        f = ContractLineForm(self.data())                 # an unticked box is simply absent
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual((f.cleaned_data['taxability'], f.cleaned_data['tax_rate']), ('out_of_scope', Decimal('0')))

    def test_an_exempt_line_stays_exempt_unless_gst_is_switched_on(self):
        f = ContractLineForm(self.data(taxability='exempt', tax_rate='0'))
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual(f.cleaned_data['taxability'], 'exempt')
        f = ContractLineForm(self.data(taxability='exempt', tax_rate='18', gst_on='on'))
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual(f.cleaned_data['taxability'], 'taxable')

    def test_callers_that_do_not_send_the_switch_keep_their_tax_settings(self):
        data = self.data()
        data.pop('gst_set')
        f = ContractLineForm(data)
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual((f.cleaned_data['taxability'], f.cleaned_data['tax_rate']), ('taxable', Decimal('18')))

    def test_the_form_remembers_which_way_the_switch_was(self):
        c = Contract.objects.create(client=self.client_obj, owner=self.u['manager'], title='T', start_date=self.today)
        off = ContractLine.objects.create(contract=c, description='a', unit_price=Decimal('1'), start_date=self.today, taxability='out_of_scope', tax_rate=Decimal('0'))
        on = ContractLine.objects.create(contract=c, description='b', unit_price=Decimal('1'), start_date=self.today)
        self.assertFalse(ContractLineForm(instance=off).initial['gst_on'])
        self.assertTrue(ContractLineForm(instance=on).initial['gst_on'])

    def test_packages_are_offered_with_their_price_billing_and_gst(self):
        starter = Service.objects.get(code='dgp-starter')
        got = service_defaults()[str(starter.pk)]
        self.assertEqual((got['price'], got['billing_model'], got['gst'], got['tax_rate'], got['sac']), ('14999.00', 'monthly', True, '18', '998361'))

    def test_a_price_that_includes_gst_is_shown_before_gst(self):
        s = Service.objects.create(name='Old pack', code='old-pack', category='Marketing', description='x', deliverables='x',
                                   default_price=Decimal('11800'), price_mode='inclusive', billing_model='monthly')
        self.assertEqual(service_defaults()[str(s.pk)]['price'], '10000.00')

    def test_the_contract_page_has_the_switch_and_the_package_data(self):
        self.login('owner')
        resp = self.client.get(reverse('crm:contract_create') + f'?client={self.client_obj.pk}')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'data-gst-toggle')
        self.assertIn(str(Service.objects.get(code='dgp-growth').pk), resp.context['service_data'])

    def test_a_contract_built_from_a_package_saves_with_gst_off(self):
        starter = Service.objects.get(code='dgp-starter')
        self.login('owner')
        post = {'title': 'Starter plan', 'owner': self.u['manager'].pk, 'start_date': self.today.isoformat(), 'notice_days': '30',
                'invoice_policy': 'draft', 'payment_terms_days': '15', 'scope': '', 'notes': '', 'src_client': self.client_obj.pk,
                'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0', 'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
                'lines-0-service': starter.pk, 'lines-0-description': 'Starter', 'lines-0-quantity': '1', 'lines-0-unit_price': '14999.00',
                'lines-0-billing_model': 'monthly', 'lines-0-start_date': self.today.isoformat(), 'lines-0-taxability': 'taxable',
                'lines-0-tax_rate': '18', 'lines-0-sac_code': '998361', 'lines-0-gst_set': '1'}
        resp = self.client.post(reverse('crm:contract_create') + f'?client={self.client_obj.pk}', post)
        self.assertEqual(resp.status_code, 302, getattr(resp, 'context', None) and resp.context['lines'].errors)
        line = ContractLine.objects.get(contract__title='Starter plan')
        self.assertEqual((line.taxability, line.tax_rate, line.unit_price), ('out_of_scope', Decimal('0'), Decimal('14999.00')))


class AccessTests(PackageCase):
    def test_the_supervisor_role_sees_and_manages_every_checklist(self):
        grants = Role.objects.get(code='studio_supervisor').grants['deliverables']
        self.assertEqual((grants['view'], grants['assign'], grants['edit']), ('company', 'company', 'company'))


class InvoiceDueDateTests(PackageCase):
    def test_a_new_invoice_is_due_on_the_day_it_is_issued(self):
        from crm.modules.billing import services as bs
        self.client_obj.payment_terms_days = 30
        inv = bs.prefill(client=self.client_obj, owner=self.u['sales'])
        self.assertEqual((inv.invoice_date, inv.due_date), (self.today, self.today))

    def test_the_invoice_page_opens_with_that_date(self):
        self.login('finance')
        resp = self.client.get(reverse('crm:invoice_create') + f'?client={self.client_obj.pk}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['form'].initial.get('due_date') or resp.context['form'].instance.due_date, self.today)


class BusyDatabaseTests(CrmTestCase):
    """A busy database must never turn opening a task into an error page."""

    def test_opening_a_task_survives_a_busy_database(self):
        from unittest import mock
        from django.db import OperationalError
        from crm.modules.studio import services as studio
        user = get_user_model().objects.create_user("busy-person", password=PASSWORD)
        with mock.patch.object(studio, '_mark_seen', side_effect=OperationalError('database is locked')):
            studio.mark_seen(user, mock.Mock(pk=1))          # no exception reaches the person

    def test_sqlite_backend_starts_transactions_by_taking_the_write_lock(self):
        from django.db import connection
        from django.conf import settings
        if connection.vendor != 'sqlite':
            self.skipTest('SQLite only')
        self.assertEqual(settings.DATABASES['default']['ENGINE'], 'config.sqlite_backend')
        with connection.cursor() as c:
            c.execute('PRAGMA busy_timeout')
            self.assertGreaterEqual(c.fetchone()[0], 20000)


class TeamLeadTests(CrmTestCase):
    """A developer or tester can be given the Team Lead role on top of their own, to create and hand out their team's work."""

    def lead(self, name='lead'):
        from crm.models import Team
        user = get_user_model().objects.create_user(name, f'{name}@example.test', PASSWORD, first_name=name.capitalize())
        profile = UserProfile.objects.get_or_create(user=user)[0]
        profile.roles.set(Role.objects.filter(code__in=('team_member', 'team_lead')))
        profile.team = Team.objects.get_or_create(name='Development Test')[0]
        profile.save()
        permissions.clear_cache(user)
        return user

    def test_the_role_exists_and_gives_team_scope_only(self):
        user = self.lead()
        for module in ('studio', 'tasks'):
            for action in ('create', 'assign'):
                self.assertEqual(permissions.get_scope(user, module, action), 'team', (module, action))
        self.assertEqual(permissions.get_scope(user, 'studio', 'approve'), 'team')   # assigning makes them the team's coordinator
        self.assertIsNone(permissions.get_scope(user, 'studio', 'override'))       # cannot step in on others
        self.assertIsNone(permissions.get_scope(user, 'invoices', 'view'))         # sees nothing outside their work

    def test_a_plain_team_member_still_cannot_create_or_assign(self):
        dev = self.u['dev']
        self.assertIsNone(permissions.get_scope(dev, 'studio', 'create'))
        self.assertIsNone(permissions.get_scope(dev, 'tasks', 'assign'))
        self.login('dev')
        self.assertEqual(self.client.get(reverse('crm:studio_new')).status_code, 403)

    def test_a_team_lead_can_open_the_new_task_page(self):
        self.client.force_login(self.lead())
        self.assertEqual(self.client.get(reverse('crm:studio_new')).status_code, 200)

    def test_a_team_lead_can_give_a_team_task_to_a_colleague(self):
        from crm.models import Requirement, WorkTask
        from crm.modules.studio import services as studio
        lead = self.lead('lead2')
        mate = self.u['dev']
        UserProfile.objects.filter(user=mate).update(team=lead.crm_profile.team)
        permissions.clear_cache(mate)
        req = Requirement.objects.create(client=self.client_obj, category='creative', created_by=lead, submitted_by=lead)
        task = WorkTask.objects.create(requirement=req, client=self.client_obj, category='creative', title='Landing page fix', status='new',
                                       coordinator=lead, created_by=lead)
        studio.assign(task, mate, lead)
        task.refresh_from_db()
        self.assertEqual(task.assignee_id, mate.pk)
