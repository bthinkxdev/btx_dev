"""Sales control: lead assignment that never leaves a lead waiting, the legacy backlog pool and click tracking."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import Client as HttpClient
from django.urls import reverse
from django.utils import timezone

from crm.core import india
from crm.models import (CompanySettings, FollowUp, Lead, LeadActivity, LeadAssignment, LeadSource,
                        Notification, UserProfile)
from crm.models.contact import ContactIntent
from crm.modules.leads import jobs as lead_jobs
from crm.modules.leads import pool
from crm.modules.leads import services as leads
from crm.modules.signoff import review
from crm.modules.worktime import services as wt

from .base import CrmTestCase

def today_at(h, m=0):
    return timezone.make_aware(datetime.combine(india.today(), time(h, m)))


class SalesCase(CrmTestCase):
    def setUp(self):
        super().setUp()
        for key in ('sales', 'sales_b'):
            UserProfile.objects.filter(user=self.u[key]).update(receives_leads=True)
        self.source = LeadSource.objects.first()

    def lead(self, owner=None, stage='contacted', pool_name='active', name='Lead', **kw):
        data = dict(name=name, phone='+919800000111', source=self.source, owner=owner, stage=stage, created_by=owner,
                    assigned_at=timezone.now() if owner else None, value=Decimal('10000'), work_pool=pool_name,
                    next_follow_up_at=timezone.now() + timedelta(days=2))
        data.update(kw)
        return Lead.objects.create(**data)

    def fu(self, lead, user, due, status='pending', **kw):
        return FollowUp.objects.create(lead=lead, assignee=user, due_at=due, status=status, **kw)

    def client_for(self, key):
        c = HttpClient()
        c.force_login(self.u[key])
        return c


# ====================================================================== P0: assignment

class AssignmentTests(SalesCase):
    def test_only_the_active_pool_counts_towards_the_open_lead_limit(self):
        UserProfile.objects.filter(user=self.u['sales']).update(open_lead_cap=2)
        for i in range(6):
            self.lead(self.u['sales'], pool_name='legacy', name=f'Old {i}')
        who = {p.user_id for p in leads.available_assignees()}
        self.assertIn(self.u['sales'].pk, who)                         # six old leads do not make them "full"
        for i in range(2):
            self.lead(self.u['sales'], name=f'Live {i}')
        self.assertNotIn(self.u['sales'].pk, {p.user_id for p in leads.available_assignees()})

    def test_when_everyone_is_at_their_limit_the_lead_still_goes_to_the_least_loaded_person(self):
        UserProfile.objects.filter(user__in=[self.u['sales'], self.u['sales_b']]).update(open_lead_cap=1)
        for _ in range(3):
            self.lead(self.u['sales'])
        self.lead(self.u['sales_b'])
        waiting = self.lead(stage='new', owner=None, assigned_at=None)
        leads.auto_assign(waiting)
        waiting.refresh_from_db()
        self.assertEqual(waiting.owner, self.u['sales_b'])             # one open lead against three
        self.assertEqual(LeadAssignment.objects.get(lead=waiting).rule, 'overflow')
        self.assertTrue(FollowUp.objects.filter(lead=waiting, status='pending').exists())
        self.assertTrue(Notification.objects.filter(event_type='lead_overflow').exists())

    def test_people_who_are_clocked_in_are_preferred(self):
        wt.on_login(self.u['sales_b'], timezone.now())
        for _ in range(4):
            waiting = self.lead(stage='new', owner=None, assigned_at=None)
            leads.auto_assign(waiting)
            waiting.refresh_from_db()
            self.assertEqual(waiting.owner, self.u['sales_b'])

    def test_with_nobody_clocked_in_everyone_stays_in_the_round(self):
        owners = set()
        for _ in range(4):
            waiting = self.lead(stage='new', owner=None, assigned_at=None)
            leads.auto_assign(waiting)
            waiting.refresh_from_db()
            owners.add(waiting.owner_id)
        self.assertEqual(owners, {self.u['sales'].pk, self.u['sales_b'].pk})

    def test_nobody_eligible_leaves_it_unassigned_for_the_alert_jobs(self):
        UserProfile.objects.update(receives_leads=False)
        waiting = self.lead(stage='new', owner=None, assigned_at=None)
        leads.auto_assign(waiting)
        waiting.refresh_from_db()
        self.assertIsNone(waiting.owner)

    def test_the_unassigned_job_retries_and_assigns_leads_that_were_waiting(self):
        UserProfile.objects.filter(user__in=[self.u['sales'], self.u['sales_b']]).update(open_lead_cap=1)
        for u in ('sales', 'sales_b'):
            self.lead(self.u[u])
        waiting = self.lead(stage='new', owner=None, assigned_at=None)
        lead_jobs.unassigned_alerts()
        waiting.refresh_from_db()
        self.assertIsNotNone(waiting.owner)


# ====================================================================== P0: the legacy pool

class LegacyPoolTests(SalesCase):
    def old_lead(self, owner, days=20, **kw):
        lead = self.lead(owner, next_follow_up_at=timezone.now() - timedelta(days=days), **kw)
        self.fu(lead, owner, timezone.now() - timedelta(days=days))
        return lead

    def test_dry_run_changes_nothing_and_apply_moves_only_old_overdue_open_leads(self):
        old = self.old_lead(self.u['sales'])
        recent = self.old_lead(self.u['sales'], days=2)
        closed = self.lead(self.u['sales'], stage='lost', next_follow_up_at=None, lost_reason='price', lost_at=timezone.now())
        out = StringIO()
        call_command('crm_legacy_pool', stdout=out)
        self.assertIn('Dry run', out.getvalue())
        old.refresh_from_db()
        self.assertEqual(old.work_pool, 'active')
        call_command('crm_legacy_pool', '--apply', stdout=StringIO())
        for lead, expected in ((old, 'legacy'), (recent, 'active'), (closed, 'active')):
            lead.refresh_from_db()
            self.assertEqual(lead.work_pool, expected)
        old.refresh_from_db()
        self.assertEqual(old.owner, self.u['sales'])                   # nobody loses their leads
        self.assertTrue(LeadActivity.objects.filter(lead=old, source_label='legacy_pool').exists())

    def test_legacy_leads_are_left_out_of_escalations_my_day_and_the_overdue_filter(self):
        old = self.old_lead(self.u['sales'])
        pool.move_to_legacy(Lead.objects.filter(pk=old.pk))
        lead_jobs.follow_up_reminders_and_escalation()
        self.assertEqual(FollowUp.objects.get(lead=old).escalation_level, 0)
        r = self.client_for('sales').get(reverse('crm:my_day'))
        self.assertContains(r, '1 older lead(s) wait in your backlog')
        self.assertEqual(r.context['overdue'], [])
        r = self.client_for('manager').get(reverse('crm:lead_list') + '?quick=overdue')
        self.assertNotContains(r, old.name + '</a>')
        r = self.client_for('manager').get(reverse('crm:lead_list') + '?quick=legacy')
        self.assertEqual(r.status_code, 200)

    def test_parked_leads_stay_off_the_working_lists_and_the_calendar(self):
        parked = self.lead(self.u['sales'], name='Parked Person', next_follow_up_at=today_at(15))
        live = self.lead(self.u['sales'], name='Live Person', next_follow_up_at=today_at(15))
        for l in (parked, live):
            self.fu(l, self.u['sales'], today_at(15))
        pool.move_to_legacy(Lead.objects.filter(pk=parked.pk))
        c = self.client_for('sales')
        for quick in ('mine', 'open', 'due_today'):
            r = c.get(reverse('crm:lead_list') + f'?quick={quick}')
            self.assertContains(r, 'Live Person', msg_prefix=quick)
            self.assertNotContains(r, 'Parked Person', msg_prefix=quick)
        r = c.get(reverse('crm:lead_list') + '?quick=legacy')
        self.assertContains(r, 'Parked Person')
        self.assertNotContains(r, 'Live Person')
        r = c.get(reverse('crm:followup_calendar'))
        self.assertContains(r, 'Live Person')
        self.assertNotContains(r, 'Parked Person')
        CompanySettings.objects.update(legacy_daily_quota=0)
        r = c.get(reverse('crm:my_day'))
        self.assertContains(r, '1 lead(s) are parked off your daily list.')

    def test_the_nightly_snapshot_and_performance_numbers_do_not_count_the_backlog(self):
        from crm.models import StaffDayStat
        from crm.modules.performance import jobs as perf_jobs
        old = self.old_lead(self.u['sales'])
        live = self.lead(self.u['sales'])
        self.fu(live, self.u['sales'], timezone.now() - timedelta(hours=2))
        pool.move_to_legacy(Lead.objects.filter(pk=old.pk))
        perf_jobs.snapshot()
        stat = StaffDayStat.objects.get(user=self.u['sales'])
        self.assertEqual(stat.overdue_followups, 1)                    # only today's own, not the 20-day-old backlog

    def test_a_daily_batch_is_released_with_a_follow_up_for_today_and_never_more_than_the_quota(self):
        for i in range(5):
            lead = self.old_lead(self.u['sales'], name=f'Old {i}')
        pool.move_to_legacy(Lead.objects.filter(owner=self.u['sales']))
        morning = today_at(8)
        self.assertEqual(pool.release_batch(self.u['sales'], quota=2, now=morning), 2)
        self.assertEqual(pool.release_batch(self.u['sales'], quota=2, now=morning), 0)    # the quota is per day
        released = Lead.objects.filter(owner=self.u['sales'], work_pool='active')
        self.assertEqual(released.count(), 2)
        for lead in released:
            fu = lead.follow_ups.get(status='pending')
            self.assertEqual(timezone.localtime(fu.due_at).date(), india.today())
            self.assertEqual(lead.next_follow_up_at, fu.due_at)
        self.assertEqual(Lead.objects.filter(work_pool='legacy').count(), 3)

    def test_nothing_is_released_after_working_hours(self):
        old = self.old_lead(self.u['sales'])
        pool.move_to_legacy(Lead.objects.filter(pk=old.pk))
        self.assertEqual(pool.release_batch(self.u['sales'], quota=5, now=today_at(21)), 0)

    def test_someone_on_leave_gets_no_batch(self):
        old = self.old_lead(self.u['sales'])
        pool.move_to_legacy(Lead.objects.filter(pk=old.pk))
        UserProfile.objects.filter(user=self.u['sales']).update(is_available=False)
        self.assertEqual(pool.release_all(quota=5, now=today_at(8)), {})

    def test_undo_puts_everything_back(self):
        old = self.old_lead(self.u['sales'])
        pool.move_to_legacy(Lead.objects.filter(pk=old.pk))
        call_command('crm_legacy_pool', '--undo', stdout=StringIO())
        old.refresh_from_db()
        self.assertEqual(old.work_pool, 'active')


# ====================================================================== P1: Close Day

class ContactTrackingTests(SalesCase):
    def test_pressing_call_is_recorded_as_intent_and_the_logged_call_links_to_it(self):
        lead = self.lead(self.u['sales'])
        c = self.client_for('sales')
        url = reverse('crm:contact_intent')
        self.assertEqual(c.post(url, {'lead': lead.pk, 'channel': 'call', 'page': 'my_day'}).status_code, 204)
        c.post(url, {'lead': lead.pk, 'channel': 'call', 'page': 'my_day'})              # a double press is one click
        self.assertEqual(ContactIntent.objects.count(), 1)
        intent = ContactIntent.objects.get()
        self.assertIsNone(intent.logged_at)
        act = leads.log_activity(lead, kind='call', outcome='connected', summary='Spoke', actor=self.u['sales'],
                                 next_due=timezone.now() + timedelta(days=1))
        intent.refresh_from_db()
        self.assertEqual(intent.activity_id, act.pk)

    def test_unlogged_presses_show_up_after_half_an_hour(self):
        lead = self.lead(self.u['sales'])
        start = timezone.make_aware(datetime.combine(india.today(), time(0, 1)))
        ContactIntent.objects.create(user=self.u['sales'], lead=lead, channel='call', clicked_at=start)
        ContactIntent.objects.create(user=self.u['sales'], lead=lead, channel='whatsapp', clicked_at=today_at(22, 50))
        self.assertEqual(review.followup_check(self.u['sales'], india.today(), today_at(23, 0))['unlogged'], 1)    # the second is still fresh

    def test_you_cannot_record_a_press_for_a_lead_you_cannot_see(self):
        lead = self.lead(self.u['sales_b'])
        r = self.client_for('sales').post(reverse('crm:contact_intent'), {'lead': lead.pk, 'channel': 'call'})
        self.assertIn(r.status_code, (403, 404))
        self.assertEqual(self.client_for('sales').post(reverse('crm:contact_intent'), {'lead': lead.pk, 'channel': 'fax'}).status_code, 400)

    def test_every_call_and_whatsapp_button_on_lead_pages_is_tracked(self):
        import re
        from pathlib import Path
        from django.conf import settings
        root = Path(settings.BASE_DIR, 'crm', 'templates', 'crm')
        for name in ('leads/_follow_up_row.html', 'leads/calendar.html', 'leads/detail.html', 'leads/list.html', 'leads/my_day.html'):
            text = (root / name).read_text(encoding='utf-8')
            for tag in re.finditer(r'<a [^>]*href="(?:tel:\{\{ (?:l|lead|fu\.lead)\.phone|https://wa\.me/\{\{ (?:l|lead|fu\.lead)\.phone)[^>]*>', text):
                if 'class="btn' in tag.group(0) or 'btn-icon' in tag.group(0):          # the buttons, not plain phone numbers
                    self.assertIn('data-contact', tag.group(0), f'{name}: {tag.group(0)[:80]}')
