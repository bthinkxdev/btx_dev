"""Phase 6 of the studio: ad and campaign records, and check-ins that are judged with dropdowns."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils import timezone

from crm.models import AdCheckin, AdRecord, Notification
from crm.modules.studio import ads, jobs
from crm.modules.studio import services as svc

from .test_studio_delivery import DeliveryBase


class AdsBase(DeliveryBase):
    def ad_task(self, category='advertisement'):
        task, who = self.working(category)
        return task, who

    def new_ad(self, task, who, **kw):
        data = dict(name='Diwali sale', platform='meta', objective='leads', budget='25,000', budget_type='total', starts_on=date(2030, 1, 5),
                    ends_on=date(2030, 1, 20), audience='Women 25 to 45 in Kochi', manager_url='https://business.facebook.com/ad/1')
        data.update(kw)
        return ads.create(task, who, **data)

    def live(self, task, who, **kw):
        ad = self.new_ad(task, who, **kw)
        return ads.set_status(ad, who, 'live')

    def checkin(self, ad, who, **kw):
        data = dict(results='on_target', cost='as_planned', reach='good', verdict='continue', note='')
        data.update(kw)
        return ads.check_in(ad, who, **data)


class RecordTests(AdsBase):
    def test_the_ads_expert_records_an_ad_with_the_details_that_matter(self):
        task, who = self.ad_task()
        ad = self.new_ad(task, who)
        self.assertEqual((ad.status, ad.platform, ad.objective, ad.budget, ad.budget_type), ('draft', 'meta', 'leads', Decimal('25000.00'), 'total'))
        self.assertEqual((ad.starts_on, ad.audience), (date(2030, 1, 5), 'Women 25 to 45 in Kochi'))
        self.assertTrue(task.events.filter(kind='ad').exists())

    def test_campaigns_work_the_same_way(self):
        task, who = self.ad_task('campaign')
        self.assertTrue(ads.applies(task))
        self.assertEqual(self.new_ad(task, who, platform='whatsapp').platform, 'whatsapp')

    def test_other_kinds_of_work_have_no_ads(self):
        task, who = self.working('creative')
        self.assertFalse(ads.applies(task))
        with self.assertRaises(PermissionDenied):
            self.new_ad(task, who)

    def test_bad_input_is_refused_with_a_reason_and_nothing_is_saved(self):
        task, who = self.ad_task()
        bad = ({'name': ''}, {'platform': 'tv'}, {'objective': 'fame'}, {'budget': 'lots'}, {'budget': '-5'}, {'budget': '9999999999'},
               {'budget_type': 'weekly'}, {'starts_on': date(2030, 2, 1), 'ends_on': date(2030, 1, 1)}, {'manager_url': 'javascript:alert(1)'})
        for kw in bad:
            with self.assertRaises(svc.WorkError, msg=str(kw)):
                self.new_ad(task, who, **kw)
        self.assertEqual(AdRecord.objects.count(), 0)

    def test_only_the_people_on_the_task_can_add_or_change_ads(self):
        task, who = self.ad_task()
        ad = self.new_ad(task, who)
        for user in (self.client_user, self.other_user, self.fresh(self.designer)):
            with self.assertRaises(PermissionDenied):
                self.new_ad(task, user)
            with self.assertRaises(PermissionDenied):
                ads.set_status(ad, user, 'live')
        for user in (self.u['sales'], self.u['owner']):                            # the coordinator and an administrator can
            self.new_ad(task, user, name=f'By {user.pk}')

    def test_an_ad_follows_a_sensible_life(self):
        task, who = self.ad_task()
        ad = self.new_ad(task, who)
        with self.assertRaises(svc.WorkError):
            ads.set_status(ad, who, 'paused', 'Not live yet')
        ad = ads.set_status(ad, who, 'live')
        self.assertIsNotNone(ad.went_live_at)
        with self.assertRaises(svc.WorkError):
            ads.set_status(ad, who, 'paused')                                      # a reason is needed
        ad = ads.set_status(ad, who, 'paused', 'Budget used faster than planned')
        ad = ads.set_status(ad, who, 'live')
        ad = ads.set_status(ad, who, 'ended', 'Offer finished')
        with self.assertRaises(svc.WorkError):
            ads.set_status(ad, who, 'live')                                        # ended is the end
        self.assertEqual(task.events.filter(kind='ad_status').count(), 4)

    def test_going_live_tells_the_client_and_the_timeline_shows_it_to_them(self):
        task, who = self.ad_task()
        self.live(task, who)
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_ad_live').exists())
        self.assertTrue(task.events.filter(kind='ad_status', visibility='client').exists())


class CheckInTests(AdsBase):
    def test_a_check_in_is_four_dropdowns_and_an_optional_note(self):
        task, who = self.ad_task()
        ad = self.live(task, who)
        c = self.checkin(ad, who, results='above', cost='lower', reach='high', verdict='scale', note='Strong week')
        self.assertEqual((c.results, c.cost, c.reach, c.verdict, c.checked_by_id), ('above', 'lower', 'high', 'scale', who.pk))
        self.assertFalse(c.is_bad)
        self.assertEqual(ad.latest_checkin().pk, c.pk)

    def test_only_the_listed_words_are_accepted(self):
        task, who = self.ad_task()
        ad = self.live(task, who)
        for bad in ({'results': '1.2% CTR'}, {'cost': 'cheap'}, {'reach': '10000'}, {'verdict': 'whatever'}, {'results': ''}):
            with self.assertRaises(svc.WorkError, msg=str(bad)):
                self.checkin(ad, who, **bad)
        self.assertEqual(AdCheckin.objects.count(), 0)

    def test_an_ad_still_being_set_up_cannot_be_checked(self):
        task, who = self.ad_task()
        with self.assertRaises(svc.WorkError):
            self.checkin(self.new_ad(task, who), who)

    def test_check_ins_are_added_and_the_newest_is_the_current_picture(self):
        task, who = self.ad_task()
        ad = self.live(task, who)
        self.checkin(ad, who, results='below')
        self.checkin(ad, who, results='on_target')
        self.assertEqual(ad.checkins.count(), 2)
        self.assertEqual(ad.latest_checkin().results, 'on_target')

    def test_a_poor_result_or_a_pause_advice_tells_the_coordinator_and_supervisor(self):
        task, who = self.ad_task()
        ad = self.live(task, who)
        self.checkin(ad, who)
        self.assertFalse(Notification.objects.filter(event_type='work_ad_attention').exists())
        self.checkin(ad, who, results='far_below', cost='much_higher', verdict='pause')
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_ad_attention').exists())
        self.assertTrue(Notification.objects.filter(user=self.supervisor, event_type='work_ad_attention').exists())
        self.assertFalse(Notification.objects.filter(user=self.client_user, event_type='work_ad_attention').exists())

    def test_the_client_cannot_check_in(self):
        task, who = self.ad_task()
        ad = self.live(task, who)
        with self.assertRaises(PermissionDenied):
            self.checkin(ad, self.client_user)


class WhatTheClientSeesTests(AdsBase):
    def test_the_client_sees_where_it_runs_and_how_it_is_going_but_not_the_money_or_the_advice(self):
        task, who = self.ad_task()
        ad = self.live(task, who)
        self.checkin(ad, who, results='below', cost='higher', verdict='adjust', note='Internal: audience too wide')
        page = self.web(self.client_user).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertContains(page, 'Your ads')
        self.assertContains(page, 'Diwali sale')
        self.assertContains(page, 'A little below the target')
        self.assertNotContains(page, '25,000')
        self.assertNotContains(page, 'Internal: audience too wide')
        self.assertNotContains(page, 'Change something')
        self.assertNotContains(page, 'Save check-in')
        self.assertNotContains(page, 'business.facebook.com')

    def test_the_team_sees_everything_and_the_forms(self):
        task, who = self.ad_task()
        ad = self.live(task, who)
        self.checkin(ad, who, note='Internal: audience too wide')
        self.login('sales')
        page = self.client.get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertContains(page, '25,000')
        self.assertContains(page, 'Internal: audience too wide')
        self.assertContains(page, 'Save check-in')
        self.assertContains(page, 'business.facebook.com')

    def test_other_clients_and_kinds_of_work_show_no_ads_card(self):
        task, who = self.working('creative')
        self.login('owner')
        self.assertNotContains(self.client.get(reverse('crm:studio_detail', args=[task.pk])), 'Add an ad or campaign')

    def test_the_whole_thing_works_from_the_task_page(self):
        task, who = self.ad_task()
        self.client.force_login(who)
        url = lambda verb: reverse('crm:studio_action', args=[task.pk, verb])  # noqa: E731
        r = self.client.post(url('ad_add'), {'name': 'Search ads', 'platform': 'google_search', 'objective': 'sales', 'budget': '500', 'budget_type': 'daily',
                                             'starts_on': '2030-02-01', 'audience': 'Kochi'})
        self.assertEqual(r.status_code, 302)
        ad = AdRecord.objects.get()
        self.assertEqual((ad.platform, ad.budget_type), ('google_search', 'daily'))
        self.client.post(url('ad_status'), {'ad': ad.pk, 'to': 'live'})
        self.client.post(url('ad_checkin'), {'ad': ad.pk, 'results': 'on_target', 'cost': 'as_planned', 'reach': 'good', 'verdict': 'continue'})
        ad.refresh_from_db()
        self.assertEqual((ad.status, ad.checkins.count()), ('live', 1))
        bad = self.client.post(url('ad_checkin'), {'ad': ad.pk, 'results': 'great', 'cost': 'as_planned', 'reach': 'good', 'verdict': 'continue'}, follow=True)
        self.assertContains(bad, 'how the results compare')
        self.assertEqual(ad.checkins.count(), 1)


class ReminderAndDashboardTests(AdsBase):
    def age(self, ad, days):
        AdRecord.objects.filter(pk=ad.pk).update(went_live_at=timezone.now() - timedelta(days=days))
        AdCheckin.objects.filter(ad=ad).update(created_at=timezone.now() - timedelta(days=days))

    def test_a_live_ad_nobody_has_checked_for_a_week_is_nudged_once_a_week(self):
        task, who = self.ad_task()
        ad = self.live(task, who)
        self.assertEqual(ads.remind(), 0)                                         # just went live
        self.age(ad, 8)
        first = ads.remind()
        self.assertGreater(first, 0)
        self.assertEqual(ads.remind(), 0)                                         # the same week: not again
        self.assertTrue(Notification.objects.filter(user=who, event_type='work_ad_checkin_due').exists())

    def test_a_recent_check_in_or_a_paused_ad_is_not_nudged(self):
        task, who = self.ad_task()
        ad = self.live(task, who)
        self.age(ad, 10)
        self.checkin(ad, who)
        self.assertEqual(ads.remind(), 0)
        ads.set_status(ad, who, 'paused', 'Client asked to wait')
        self.age(ad, 10)
        self.assertEqual(ads.remind(), 0)

    def test_the_studio_reminder_job_includes_it(self):
        task, who = self.ad_task()
        self.age(self.live(task, who), 9)
        self.assertGreater(jobs.reminders(), 0)

    def test_the_dashboard_counts_live_unchecked_and_below_target_ads(self):
        task, who = self.ad_task()
        a = self.live(task, who, name='A')
        b = self.live(task, who, name='B')
        c = self.live(task, who, name='C')
        self.checkin(a, who, results='above')
        self.checkin(b, who, results='far_below', verdict='adjust')
        self.age(c, 9)
        self.login('owner')
        cards = {x.key: x for x in self.client.get(reverse('crm:dashboard_studio')).context['cards']}
        self.assertEqual((cards['ads_live'].value, cards['ads_check'].value, cards['ads_below'].value), (3, 1, 1))

    def test_a_specialist_only_counts_their_own_ads(self):
        task, who = self.ad_task()
        self.live(task, who)
        other = self.request('advertisement', brief={'ad_objective': 'Sales', 'promoted': 'Gold', 'target_audience': 'Everyone', 'ad_platforms': ['YouTube']}).tasks.get()
        svc.assign(other, self.ads, self.u['sales'])
        svc.transition(other, 'editing', self.fresh(self.ads))
        self.live(other, self.fresh(self.ads), name='Someone else')
        self.assertEqual(ads.live_ads_for(self.u['owner']).count(), 2)
        self.assertEqual(ads.live_ads_for(self.fresh(self.ads)).count(), 2 if who.pk == self.ads.pk else 1)
