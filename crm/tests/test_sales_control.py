"""Sales control: lead assignment that never leaves a lead waiting, parked leads and their daily review, and click tracking."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import Client as HttpClient
from django.urls import reverse
from django.utils import timezone

from crm.core import india
from crm.models import (CompanySettings, FollowUp, Lead, LeadActivity, LeadAssignment, LeadSource, LeadTag,
                        Notification, ParkedReview, UserProfile)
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
        CompanySettings.objects.update(legacy_daily_quota=0)
        r = self.client_for('sales').get(reverse('crm:my_day'))
        self.assertContains(r, '1 lead(s) are parked off your daily list.')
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

    def test_undo_puts_everything_back(self):
        old = self.old_lead(self.u['sales'])
        pool.move_to_legacy(Lead.objects.filter(pk=old.pk))
        call_command('crm_legacy_pool', '--undo', stdout=StringIO())
        old.refresh_from_db()
        self.assertEqual(old.work_pool, 'active')


# ====================================================================== the daily review of parked leads

def next_working_day(d=None):
    d = d or india.today()
    while not india.is_working_day(d):
        d += timedelta(days=1)
    return d


class ParkedReviewTests(SalesCase):
    def setUp(self):
        super().setUp()
        self.day = next_working_day()
        self.robotic = LeadTag.objects.create(name=pool.ROBOTIC_TAG)
        self.inactive = LeadTag.objects.create(name=pool.INACTIVE_TAG)

    def parked(self, n, tag=None, owner=None, **kw):
        out = []
        for i in range(n):
            lead = self.lead(owner or self.u['sales'], name=f'Parked {len(out)} {kw.get("value", "")}', **kw)
            FollowUp.objects.create(lead=lead, assignee=lead.owner, due_at=timezone.now() - timedelta(days=30))
            lead.tags.add(tag or self.robotic)
            out.append(lead)
        pool.move_to_legacy(Lead.objects.filter(pk__in=[l.pk for l in out]))
        return out

    def queue(self, day=None):
        with mock.patch.object(india, 'today', return_value=day or self.day):
            return list(pool.review_queue(self.u['sales'], day or self.day))

    def test_the_queue_is_capped_robotic_first_and_made_once_a_day(self):
        CompanySettings.objects.update(legacy_daily_quota=3)
        inactive = self.parked(2, self.inactive, value=Decimal('90000'))
        robotic = self.parked(4)
        rows = self.queue()
        self.assertEqual(len(rows), 3)
        self.assertTrue({r.lead_id for r in rows} <= {l.pk for l in robotic})          # Robotic before Inactive, whatever the value
        self.assertEqual(len(self.queue()), 3)                                           # the same offers, not a new batch
        self.assertEqual(ParkedReview.objects.count(), 3)
        self.assertNotIn(inactive[0].pk, {r.lead_id for r in rows})

    def test_nothing_is_offered_when_the_review_is_off_or_on_a_day_off(self):
        self.parked(2)
        CompanySettings.objects.update(legacy_daily_quota=0)
        self.assertEqual(self.queue(), [])
        CompanySettings.objects.update(legacy_daily_quota=5)
        off = self.day
        while india.is_working_day(off):
            off += timedelta(days=1)
        self.assertEqual(self.queue(off), [])

    def test_work_it_puts_the_lead_on_the_daily_list_with_the_chosen_next_step(self):
        lead = self.parked(1)[0]
        review = self.queue()[0]
        due = timezone.now() + timedelta(days=1)
        with mock.patch.object(india, 'today', return_value=self.day):
            pool.work(review, self.u['sales'], kind='whatsapp', due_at=due, purpose='Send the new offer')
        lead.refresh_from_db()
        self.assertEqual(lead.work_pool, 'active')
        self.assertFalse(lead.tags.exists())
        pending = list(lead.follow_ups.filter(status='pending'))
        self.assertEqual([(f.kind, f.purpose) for f in pending], [('whatsapp', 'Send the new offer')])
        self.assertEqual(lead.next_follow_up_at, pending[0].due_at)
        self.assertEqual(ParkedReview.objects.get(pk=review.pk).decision, 'worked')

    def test_put_back_keeps_it_parked_for_the_waiting_period_and_three_in_a_row_make_it_inactive(self):
        lead = self.parked(1)[0]
        day = self.day
        for i in range(3):
            review = self.queue(day)[0]
            with mock.patch.object(india, 'today', return_value=day):
                pool.put_back(review, self.u['sales'], reason='no_answer')
            self.assertEqual(self.queue(day + timedelta(days=1)), [])                    # not offered again straight away
            day = next_working_day(day + timedelta(days=61))
        lead.refresh_from_db()
        self.assertEqual(lead.work_pool, 'legacy')
        self.assertEqual(list(lead.tags.values_list('name', flat=True)), [pool.INACTIVE_TAG])

    def test_close_marks_the_lead_lost_and_offers_lapse_at_the_end_of_the_day(self):
        a, b = self.parked(2)
        rows = {r.lead_id: r for r in self.queue()}
        with mock.patch.object(india, 'today', return_value=self.day):
            pool.close(rows[a.pk], self.u['sales'], reason='invalid', notes='Number does not exist')
        a.refresh_from_db()
        self.assertEqual((a.stage, a.lost_reason), ('lost', 'invalid'))
        tomorrow = next_working_day(self.day + timedelta(days=1))
        self.assertEqual([r.lead_id for r in self.queue(tomorrow)], [b.pk])                # the undecided one comes back
        self.assertEqual(ParkedReview.objects.get(pk=rows[b.pk].pk).decision, 'expired')
        self.assertEqual(pool.day_summary(self.u['sales'], self.day), {'offered': 2, 'worked': 0, 'put_back': 0, 'closed': 1, 'left': 1})

    def test_undecided_offers_come_back_first_on_top_of_the_new_batch_until_decided(self):
        CompanySettings.objects.update(legacy_daily_quota=2)
        leads_ = self.parked(7)
        day1 = self.queue()
        with mock.patch.object(india, 'today', return_value=self.day):
            pool.put_back(day1[0], self.u['sales'], reason='not_now')
        day2_date = next_working_day(self.day + timedelta(days=1))
        day2 = self.queue(day2_date)
        self.assertEqual(len(day2), 3)                                                     # 1 left over + 2 new
        self.assertEqual(day2[0].lead_id, day1[1].lead_id)                                 # carried first
        self.assertEqual([r.previous for r in day2], ['expired', None, None])
        day3 = self.queue(next_working_day(day2_date + timedelta(days=1)))                 # nothing decided on day 2
        self.assertEqual(len(day3), 5)
        self.assertEqual([r.lead_id for r in day3[:3]], [r.lead_id for r in day2])
        self.assertNotIn(day1[0].lead_id, {r.lead_id for r in day3})                       # put back stays away
        self.assertEqual(len({r.lead_id for r in day3}), 5)
        self.assertTrue({r.lead_id for r in day3} <= {l.pk for l in leads_})

    def test_a_carried_lead_that_left_the_pool_is_not_offered_again(self):
        a, b = self.parked(2)
        self.queue()
        Lead.objects.filter(pk=a.pk).update(work_pool='active')
        tomorrow = next_working_day(self.day + timedelta(days=1))
        self.assertEqual([r.lead_id for r in self.queue(tomorrow)], [b.pk])

    def test_only_the_owner_decides_and_only_once(self):
        self.parked(1)
        review = self.queue()[0]
        with mock.patch.object(india, 'today', return_value=self.day):
            with self.assertRaises(leads.LeadError):
                pool.put_back(review, self.u['sales_b'], reason='not_now')
            pool.put_back(review, self.u['sales'], reason='not_now')
            with self.assertRaises(leads.LeadError):
                pool.close(review, self.u['sales'], reason='no_response')

    def test_my_day_shows_the_review_and_the_buttons_work(self):
        lead = self.parked(1)[0]
        c = self.client_for('sales')
        with mock.patch.object(india, 'today', return_value=self.day), mock.patch.object(india, 'is_working_day', return_value=True):
            r = c.get(reverse('crm:my_day') + '?tab=review')
            self.assertContains(r, 'Parked leads to review: 0 of 1 done')
            self.assertContains(r, 'wa.me/')
            self.assertEqual(r.context['first_tab'], 'review')
            review = ParkedReview.objects.get(lead=lead)
            tomorrow = (timezone.localtime() + timedelta(days=1)).date().isoformat()
            r = c.post(reverse('crm:parked_review_decide', args=[review.pk]),
                       {'decision': 'work', 'kind': 'call', 'date': tomorrow, 'time': '11:00'})
            self.assertRedirects(r, reverse('crm:my_day') + '?tab=review', fetch_redirect_response=False)
        lead.refresh_from_db()
        self.assertEqual(lead.work_pool, 'active')

    def test_planning_a_follow_up_or_a_new_enquiry_brings_a_parked_lead_back(self):
        planned, enquired = self.parked(2)
        leads.schedule_follow_up(planned, kind='call', due_at=timezone.now() + timedelta(days=1), assignee=self.u['sales'],
                                 actor=self.u['sales'])
        leads.attach_enquiry(enquired, 'Repeat enquiry via Meta', source=self.source)
        for lead in (planned, enquired):
            lead.refresh_from_db()
            self.assertEqual(lead.work_pool, 'active')
            self.assertFalse(lead.tags.exists())
            self.assertTrue(LeadActivity.objects.filter(lead=lead, source_label='unparked').exists())
        r = self.client_for('sales').get(reverse('crm:lead_detail', args=[self.parked(1)[0].pk]))
        self.assertContains(r, 'Parked: this lead is off the daily list (Robotic follow-up)')

    def test_the_daily_job_offers_and_tells_each_owner_once(self):
        self.parked(2)
        with mock.patch.object(india, 'today', return_value=self.day):
            self.assertEqual(pool.build_all_queues(self.day), {self.u['sales'].pk: 2})
            pool.build_all_queues(self.day)
        self.assertEqual(Notification.objects.filter(user=self.u['sales'], event_type='parked_review').count(), 1)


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


class HiddenFromLeadListTests(SalesCase):
    """Parked and lost leads stay off the Leads list and the board; a search or the matching filter still finds them."""

    def setUp(self):
        super().setUp()
        owner = self.u['sales']
        self.open = self.lead(owner, name='Working Lead')
        self.parked = self.lead(owner, name='Parked Lead', pool_name='legacy')
        self.lost = self.lead(owner, name='Lost Lead', stage='lost')
        self.won = self.lead(owner, name='Won Lead', stage='won')

    def names(self, **params):
        r = self.client_for('sales').get(reverse('crm:lead_list'), params)
        self.assertEqual(r.status_code, 200)
        return {l.name for l in r.context['object_list']}

    def test_the_default_list_shows_only_working_and_won_leads(self):
        self.assertEqual(self.names(), {'Working Lead', 'Won Lead'})

    def test_search_and_filters_still_find_them(self):
        self.assertIn('Parked Lead', self.names(q='Parked'))
        self.assertIn('Lost Lead', self.names(q='Lost'))
        self.assertIn('Parked Lead', self.names(quick='legacy'))
        self.assertEqual(self.names(stage='lost'), {'Lost Lead'})
        self.assertEqual(self.names(stage='contacted'), {'Working Lead'})               # a stage filter alone never shows parked

    def test_the_board_leaves_parked_leads_out(self):
        r = self.client_for('sales').get(reverse('crm:pipeline'))
        shown = {c.name for col in r.context['columns'] for c in col['cards']}
        self.assertIn('Working Lead', shown)
        self.assertNotIn('Parked Lead', shown)
