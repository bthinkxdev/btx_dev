"""Sales control: lead assignment that never leaves a lead waiting, the legacy backlog pool, Close Day, screenshot evidence,
the live board and click tracking."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from io import StringIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client as HttpClient
from django.urls import reverse
from django.utils import timezone

from crm.core import india
from crm.models import (AuditLog, CompanySettings, DayClose, DayEvidence, FollowUp, Lead, LeadActivity, LeadAssignment, LeadSource,
                        Notification, UserProfile)
from crm.models.contact import ContactIntent
from crm.modules.closeday import jobs as closeday_jobs
from crm.modules.closeday import services as closeday
from crm.modules.leads import jobs as lead_jobs
from crm.modules.leads import pool
from crm.modules.leads import services as leads
from crm.modules.worktime import services as wt

from .base import PASSWORD, CrmTestCase

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 64


def png(name='a.png', extra=b''):
    return SimpleUploadedFile(name, PNG + extra, content_type='image/png')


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

    def set_mode(self, mode):
        CompanySettings.objects.filter(pk=CompanySettings.get().pk).update(closeday_mode=mode)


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

class CloseDayTests(SalesCase):
    def setUp(self):
        super().setUp()
        self.s = self.u['sales']
        self.set_mode('hard')

    def due_today(self, lead=None, h=23):
        lead = lead or self.lead(self.s)
        return self.fu(lead, self.s, today_at(h, 30)), lead

    def test_a_follow_up_due_today_blocks_and_finishing_it_with_a_next_step_clears_it(self):
        fu, _ = self.due_today()
        g = closeday.gate(self.s)
        self.assertFalse(g['ready'])
        self.assertEqual(g['blockers'], 1)
        leads.complete_follow_up(fu, outcome='Spoke, wants a quote', next_due=timezone.now() + timedelta(days=2), actor=self.s)
        g = closeday.gate(self.s)
        self.assertTrue(g['ready'])
        self.assertEqual((g['done'], g['due_total']), (1, 1))

    def test_the_old_backlog_never_blocks_the_gate(self):
        for i in range(30):
            lead = self.lead(self.s, name=f'Late {i}')
            self.fu(lead, self.s, timezone.now() - timedelta(days=5 + i))
        legacy = self.lead(self.s, pool_name='legacy')
        self.fu(legacy, self.s, today_at(23, 0))
        g = closeday.gate(self.s)
        self.assertTrue(g['ready'])
        self.assertEqual(g['due_total'], 0)

    def test_a_new_lead_must_be_contacted_before_the_day_can_close(self):
        new = self.lead(self.s, stage='new', assigned_at=timezone.now())
        self.assertEqual([l.pk for l in closeday.gate(self.s)['new_leads_left']], [new.pk])
        leads.log_activity(new, kind='call', outcome='no_answer', summary='Rang twice', actor=self.s,
                           next_due=timezone.now() + timedelta(days=1, hours=1))
        self.assertTrue(closeday.gate(self.s)['ready'])

    def test_moving_every_follow_up_to_another_day_asks_for_screenshots(self):
        fu, lead = self.due_today()
        leads.postpone_follow_up(fu, new_due=timezone.now() + timedelta(days=1), reason='Client travelling', actor=self.s)
        g = closeday.gate(self.s)
        self.assertEqual((g['moved'], g['done'], g['evidence_needed'], g['ready']), (1, 0, 1, False))
        closeday.add_evidence(self.s, png(), lead=lead, kind='chat')
        self.assertTrue(closeday.gate(self.s)['ready'])

    def test_no_screenshots_are_needed_when_something_was_actually_done(self):
        fu1, _ = self.due_today()
        fu2, _ = self.due_today()
        leads.complete_follow_up(fu1, outcome='Done', next_due=timezone.now() + timedelta(days=1), actor=self.s)
        leads.postpone_follow_up(fu2, new_due=timezone.now() + timedelta(days=1), reason='Busy', actor=self.s)
        g = closeday.gate(self.s)
        self.assertEqual(g['evidence_needed'], 0)
        self.assertTrue(g['ready'])

    def test_a_rejected_screenshot_no_longer_counts_and_the_same_picture_cannot_be_used_twice(self):
        fu, _ = self.due_today()
        leads.postpone_follow_up(fu, new_due=timezone.now() + timedelta(days=1), reason='Busy', actor=self.s)
        row = closeday.add_evidence(self.s, png())
        with self.assertRaises(closeday.CloseDayError):
            closeday.add_evidence(self.u['sales_b'], png())              # the same bytes again, by someone else
        closeday.review_evidence(row, self.u['manager'], accept=False, note='Not a call log')
        self.assertFalse(closeday.gate(self.s)['ready'])
        self.assertTrue(Notification.objects.filter(user=self.s, event_type='closeday_evidence').exists())

    def test_only_images_are_accepted_and_nobody_reviews_their_own(self):
        with self.assertRaises(closeday.CloseDayError):
            closeday.add_evidence(self.s, SimpleUploadedFile('x.pdf', b'%PDF-1.4 hello', content_type='application/pdf'))
        with self.assertRaises(closeday.CloseDayError):
            closeday.add_evidence(self.s, SimpleUploadedFile('fake.png', b'not a picture at all', content_type='image/png'))
        row = closeday.add_evidence(self.s, png('b.png', b'1'))
        with self.assertRaises(closeday.CloseDayError):
            closeday.review_evidence(row, self.s, accept=True)

    def test_hard_mode_refuses_to_close_and_to_sign_out_until_it_is_clear(self):
        self.due_today()
        with self.assertRaises(closeday.CloseDayError):
            closeday.close_day(self.s)
        c = self.client_for('sales')
        wt.on_login(self.s, timezone.now())
        r = c.post(reverse('crm:logout'))
        self.assertRedirects(r, reverse('crm:close_day'), fetch_redirect_response=False)
        self.assertIn('_auth_user_id', c.session)                         # still signed in
        self.assertEqual(c.post(reverse('crm:close_day_submit')).status_code, 302)
        self.assertIn('_auth_user_id', c.session)

    def test_closing_a_clear_day_signs_out_and_the_report_carries_the_close_line(self):
        c = self.client_for('sales')
        wt.on_login(self.s, timezone.now())
        r = c.post(reverse('crm:close_day_submit'))
        self.assertEqual(r.status_code, 302)
        self.assertNotIn('_auth_user_id', c.session)
        self.assertIn('report=', r['Location'])
        row = DayClose.objects.get(user=self.s, day=india.today())
        self.assertEqual(row.status, 'closed')
        from crm.models import DailyReport
        self.assertIn('Close day: Closed at', DailyReport.objects.filter(user=self.s).latest('id').text)
        self.assertTrue(AuditLog.objects.filter(action='closeday.closed').exists())

    def test_the_gate_is_checked_again_if_new_work_arrives_after_closing(self):
        closeday.close_day(self.s)
        self.assertTrue(closeday.logout_allowed(self.s)[0])
        self.lead(self.s, stage='new', assigned_at=timezone.now())
        self.assertFalse(closeday.logout_allowed(self.s)[0])

    def test_soft_mode_never_blocks_but_records_what_was_left_and_tells_the_manager(self):
        self.set_mode('soft')
        self.due_today()
        c = self.client_for('sales')
        wt.on_login(self.s, timezone.now())
        r = c.post(reverse('crm:logout'))
        self.assertRedirects(r, reverse('crm:login') + '?report=' + r['Location'].split('report=')[1], fetch_redirect_response=False)
        row = DayClose.objects.get(user=self.s)
        self.assertEqual(row.status, 'forced')
        self.assertEqual(len(row.snapshot['followups_left']), 1)

    def test_when_the_mode_is_off_nothing_changes(self):
        self.set_mode('off')
        self.due_today()
        self.assertTrue(closeday.logout_allowed(self.s)[0])
        self.assertFalse(DayClose.objects.exists())

    def test_people_who_are_not_salespeople_are_never_gated(self):
        for key in ('manager', 'finance', 'pm'):
            self.assertFalse(closeday.applies_to(self.u[key]))
            self.assertTrue(closeday.logout_allowed(self.u[key])[0])

    def test_a_manager_can_close_a_day_with_a_reason_but_not_without_one_or_for_themselves(self):
        self.due_today()
        with self.assertRaises(closeday.CloseDayError):
            closeday.close_day(self.s, actor=self.u['manager'], reason=' ')
        row = closeday.close_day(self.s, actor=self.u['manager'], reason='Phone broke, handled by me')
        self.assertEqual((row.status, row.override_by), ('override', self.u['manager']))
        self.assertTrue(closeday.logout_allowed(self.s)[0])
        r = self.client_for('manager').post(reverse('crm:closeday_override', args=[self.u['manager'].pk]), {'reason': 'me'})
        self.assertEqual(r.status_code, 403)
        r = self.client_for('sales_b').post(reverse('crm:closeday_override', args=[self.s.pk]), {'reason': 'x'})
        self.assertEqual(r.status_code, 403)

    def test_a_day_nobody_closed_is_recorded_as_missed_once(self):
        yesterday = india.today() - timedelta(days=1)
        wt.on_login(self.s, timezone.now() - timedelta(days=1))
        wt.on_logout(self.s, now=timezone.now() - timedelta(days=1) + timedelta(hours=1))
        self.assertEqual(closeday.mark_missed(yesterday), 1)
        self.assertEqual(closeday.mark_missed(yesterday), 0)
        self.assertEqual(DayClose.objects.get(user=self.s, day=yesterday).status, 'missed')
        self.assertTrue(Notification.objects.filter(event_type='closeday_missed').exists())

    def test_the_soft_launch_becomes_hard_after_its_length(self):
        self.set_mode('soft')
        company = CompanySettings.get()
        company.closeday_soft_started_on = india.today() - timedelta(days=3)
        company.save()
        self.assertFalse(closeday.upgrade_if_due())
        company.closeday_soft_started_on = india.today() - timedelta(days=7)
        company.save()
        self.assertTrue(closeday_jobs.nightly()['upgraded'])
        self.assertEqual(CompanySettings.get().closeday_mode, 'hard')

    def test_soft_launch_without_a_start_date_starts_the_week_today(self):
        self.set_mode('soft')
        closeday.upgrade_if_due()
        self.assertEqual(CompanySettings.get().closeday_soft_started_on, india.today())

    def test_the_rollout_command(self):
        self.set_mode('off')
        out = StringIO()
        call_command('crm_closeday', 'start', stdout=out)
        self.assertEqual(CompanySettings.get().closeday_mode, 'soft')
        self.assertIn('becomes hard on', out.getvalue())
        call_command('crm_closeday', 'hard', stdout=StringIO())
        self.assertEqual(CompanySettings.get().closeday_mode, 'hard')

    def test_the_reminder_goes_to_clocked_in_people_with_items_left_once(self):
        if not india.is_working_day(india.today()):
            self.skipTest('reminders only go out on working days')
        self.due_today()
        wt.on_login(self.s, timezone.now())
        evening = today_at(18, 15)
        self.assertEqual(closeday.remind(now=evening), 1)
        closeday.remind(now=evening)
        self.assertEqual(Notification.objects.filter(user=self.s, event_type='closeday_reminder').count(), 1)
        self.assertEqual(closeday.remind(now=today_at(11)), 0)               # not yet the end of the day

    def test_the_close_page_and_my_day_show_the_state(self):
        self.due_today()
        c = self.client_for('sales')
        r = c.get(reverse('crm:close_day'))
        self.assertContains(r, 'Finish the items above')
        r = c.get(reverse('crm:my_day'))
        self.assertContains(r, 'before you can close the day')
        self.assertEqual(self.client_for('manager').get(reverse('crm:close_day')).status_code, 302)

    def test_screenshots_can_only_be_seen_by_their_owner_and_the_team_manager(self):
        row = closeday.add_evidence(self.s, png())
        url = reverse('crm:closeday_evidence_file', args=[row.pk])
        self.assertEqual(self.client_for('sales').get(url).status_code, 200)
        self.assertEqual(self.client_for('manager').get(url).status_code, 200)
        self.assertEqual(self.client_for('sales_b').get(url).status_code, 403)
        self.assertEqual(self.client_for('finance').get(url).status_code, 403)

    def test_uploading_through_the_page(self):
        fu, _ = self.due_today()
        leads.postpone_follow_up(fu, new_due=timezone.now() + timedelta(days=1), reason='Busy', actor=self.s)
        c = self.client_for('sales')
        r = c.post(reverse('crm:closeday_evidence_upload'), {'image': [png('one.png', b'1'), png('two.png', b'2')], 'kind': 'chat'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(DayEvidence.objects.filter(user=self.s).count(), 2)


# ====================================================================== P2: live board and click tracking

class LiveBoardTests(SalesCase):
    def test_managers_see_their_team_and_salespeople_cannot_open_it(self):
        wt.on_login(self.u['sales'], timezone.now())
        lead = self.lead(self.u['sales'])
        self.fu(lead, self.u['sales'], timezone.now() - timedelta(hours=3))
        r = self.client_for('manager').get(reverse('crm:live_board'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Sales')                                    # the person's name
        self.assertEqual(r.context['totals']['working'], 1)
        self.assertEqual(r.context['totals']['overdue'], 1)
        self.assertEqual(self.client_for('sales').get(reverse('crm:live_board')).status_code, 403)

    def test_the_refresh_partial_returns_only_the_rows(self):
        r = self.client_for('manager').get(reverse('crm:live_board') + '?partial=1')
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, '<html')

    def test_a_manager_can_accept_or_reject_a_screenshot_but_a_salesperson_cannot(self):
        row = closeday.add_evidence(self.u['sales'], png())
        r = self.client_for('sales_b').post(reverse('crm:closeday_evidence_review', args=[row.pk, 'accept']))
        self.assertEqual(r.status_code, 403)
        self.client_for('manager').post(reverse('crm:closeday_evidence_review', args=[row.pk, 'accept']))
        row.refresh_from_db()
        self.assertEqual(row.status, 'accepted')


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
        self.assertEqual(closeday.gate(self.u['sales'], now=today_at(23, 0))['unlogged_contacts'], 1)    # the second is still fresh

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
