"""The monthly round: the plan as the limit for work people make, studio tasks that follow the plan, packages that follow the agreement, escalations, the
client's monthly report, and files attached to a new request."""
from __future__ import annotations

from datetime import date, timedelta
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from crm.core import india, ops
from crm.models import (AdRecord, AuditLog, Contract, Deliverable, Notification, OperationalException, PlanItem, WorkExtra, WorkPackage,
                        WorkTask)
from crm.modules.deliverables import services as ds
from crm.modules.studio import ads, monthly, release, storage
from crm.modules.studio import services as svc

from .test_studio import photo
from .test_studio_delivery import mp4, pdf
from .test_studio_integration import LinkBase


class MonthlyBase(LinkBase):
    def auto_plan(self, quantity=2):
        """A plan whose posters are studio work: `quantity` a month, due today, so this month always has them."""
        self.tpl_poster.auto_studio = True
        self.tpl_poster.frequency, self.tpl_poster.weekdays, self.tpl_poster.month_days = 'monthly', '', str(self.today.day)
        self.tpl_poster.quantity = quantity
        self.tpl_poster.save()
        return self.plan()

    def soon(self, plan):
        """This month's studio posters."""
        return list(Deliverable.objects.filter(plan=plan, title='Poster', due_date__gte=self.today, due_date__lte=self.today + timedelta(days=7))
                    .exclude(status='cancelled').order_by('due_date'))

    def send_soon(self, plan):
        """The coordinator presses Send to the studio on this month's posters."""
        return [t for d in self.soon(plan) for t in svc.send_all_to_studio(d, self.u['owner'])]

    def by_hand(self, actor=None, **kw):
        return self.request('creative', actor=actor or self.u['owner'], **kw).tasks.get()


# =========================================================== the plan sets the limit; people make the work

class PlanLimitTests(MonthlyBase):
    def test_the_switch_travels_from_the_service_to_the_clients_plan(self):
        plan = self.auto_plan()
        flags = {i.title: i.auto_studio for i in PlanItem.objects.filter(plan=plan)}
        self.assertEqual((flags['Poster'], flags['Monthly report']), (True, False))

    def test_nothing_is_made_automatically(self):
        self.auto_plan()
        monthly.run()
        self.assertFalse(WorkTask.objects.exists())

    def test_a_task_made_by_hand_takes_a_place_in_the_month(self):
        plan = self.auto_plan(quantity=2)
        task = self.by_hand()
        slot = self.soon(plan)[0]
        self.assertEqual(task.deliverable_id, slot.pk)
        self.assertEqual(svc.plan_allowance(self.client_obj, 'creative'), {'limit': 2, 'used': 1, 'left': 1, 'month': self.today.strftime('%B'),
                                                                          'noun': 'design'})
        self.assertIn(f'Design 1 of 2 in the {self.today:%B} plan', svc.plan_line(task))
        self.assertTrue(slot.events.filter(text__contains=task.number).exists())

    def test_a_request_from_the_client_counts_too(self):
        self.auto_plan(quantity=2)
        task = self.request('creative').tasks.get()
        self.assertIsNotNone(task.deliverable_id)

    def test_past_the_limit_the_task_is_still_made_and_marked_as_an_extra(self):
        self.auto_plan(quantity=1)
        self.by_hand()
        extra_task = self.by_hand()
        self.assertIsNone(extra_task.deliverable_id)
        (extra,) = self.extras(task=extra_task)
        self.assertEqual(extra.kind, 'quota')
        self.assertIn('all 1 included', extra.detail)
        self.assertIn('marked as an extra', svc.plan_line(extra_task))

    def test_a_cancelled_task_gives_its_place_back(self):
        self.auto_plan(quantity=1)
        task = self.by_hand()
        svc.transition(task, 'cancelled', self.u['owner'], reason='Client dropped this one')
        self.assertEqual(svc.plan_allowance(self.client_obj, 'creative')['left'], 1)
        self.assertIsNotNone(self.by_hand().deliverable_id)

    def test_a_plan_change_never_cancels_a_task_a_person_made(self):
        plan = self.auto_plan(quantity=1)
        task = self.by_hand()
        ds.set_paused(self.soon(plan)[0].plan_item, self.u['manager'], True)
        task.refresh_from_db()
        self.assertNotEqual(task.status, 'cancelled')

    def test_other_kinds_of_work_are_not_counted(self):
        self.auto_plan(quantity=1)
        task = self.request('video', actor=self.u['owner'], brief={'video_type': 'Reel or short video', 'video_objective': 'Showroom'}).tasks.get()
        self.assertIsNone(task.deliverable_id)
        self.assertEqual(self.extras(task=task), [])

    def test_work_counted_in_the_plan_is_never_outside_the_package(self):
        self.package('creative', monthly=1)
        self.auto_plan(quantity=2)
        self.by_hand()
        self.by_hand()
        self.assertEqual(WorkExtra.objects.count(), 0)

    def test_the_task_page_shows_the_months_use(self):
        self.auto_plan(quantity=2)
        task = self.by_hand()
        self.login('owner')
        self.assertContains(self.client.get(reverse('crm:studio_detail', args=[task.pk])), '1 of 2 designs used')

    def test_it_is_a_registered_job(self):
        from crm.core import jobs as core_jobs
        names = str(core_jobs.__dict__)
        for name in ('work.monthly', 'work.escalations', 'work.report_reminders'):
            self.assertIn(name, names)

    def test_every_unit_can_also_be_sent_with_one_button(self):
        d = self.promise(quantity=3)
        self.login('owner')
        self.assertContains(self.client.get(reverse('crm:deliverable_detail', args=[d.pk])), 'Send all 3')
        r = self.client.post(reverse('crm:deliverable_action', args=[d.pk, 'studio']), {'all': '1'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(d.studio_tasks.count(), 3)


# =========================================================== studio tasks follow the plan

class KeepingStepTests(MonthlyBase):
    def sent(self):
        d = self.promise()
        return d, svc.send_deliverable_to_studio(d, self.u['owner'])

    def test_moving_the_promise_moves_the_studio_task(self):
        d, task = self.sent()
        new = self.today + timedelta(days=12)
        ds.reschedule(d.pk, self.u['manager'], new_date=new, reason='Client asked for a later date')
        task.refresh_from_db()
        self.assertEqual((task.deadline, task.client_deadline), (new, new))
        self.assertTrue(task.events.filter(kind='deadline').exists())

    def test_a_deadline_the_coordinator_set_earlier_is_kept(self):
        d, task = self.sent()
        early = self.today + timedelta(days=1)
        svc.set_deadline(task, self.u['owner'], early, reason='We want it early')
        ds.reschedule(d.pk, self.u['manager'], new_date=self.today + timedelta(days=12), reason='Client asked for a later date')
        task.refresh_from_db()
        self.assertEqual((task.deadline, task.client_deadline), (early, self.today + timedelta(days=12)))

    def test_cancelling_the_promise_cancels_work_nobody_started(self):
        d, task = self.sent()
        ds.close_out(d.pk, self.u['manager'], skip=True, reason='Client skipped this month')
        task.refresh_from_db()
        self.assertEqual(task.status, 'cancelled')
        self.assertIn('Cancelled automatically', task.events.filter(kind='status').latest('id').summary)

    def test_work_already_started_is_never_cancelled_behind_anyones_back(self):
        d, task = self.sent()
        svc.assign(task, self.designer, self.u['sales'])
        svc.transition(task, 'editing', self.fresh(self.designer))
        ds.close_out(d.pk, self.u['manager'], skip=False, reason='Scheduled by mistake')
        task.refresh_from_db()
        self.assertEqual(task.status, 'editing')
        self.assertTrue(Notification.objects.filter(event_type='work_promise_closed').exists())

    def test_starting_the_work_starts_the_promise_so_a_plan_edit_cannot_cancel_it(self):
        plan = self.auto_plan(quantity=1)
        self.send_soon(plan)
        d = self.soon(plan)[0]
        task = d.studio_tasks.get()
        svc.assign(task, self.designer, self.u['owner'])
        svc.transition(task, 'editing', self.fresh(self.designer))
        d.refresh_from_db()
        self.assertEqual(d.status, 'in_progress')
        ds.set_paused(d.plan_item, self.u['manager'], True)
        d.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual((d.status, task.status), ('in_progress', 'editing'))

    def test_pausing_a_plan_item_cancels_the_unstarted_work_made_from_it(self):
        plan = self.auto_plan(quantity=1)
        self.send_soon(plan)
        d = self.soon(plan)[-1]
        task = d.studio_tasks.get()
        if d.due_date <= self.today - timedelta(days=1):
            self.skipTest('nothing in the future to cancel')
        ds.set_paused(d.plan_item, self.u['manager'], True)
        task.refresh_from_db()
        self.assertEqual(task.status, 'cancelled')

    def test_ending_the_agreement_cancels_unstarted_future_work(self):
        plan = self.auto_plan(quantity=1)
        self.send_soon(plan)
        c = plan.contract
        Contract.objects.filter(pk=c.pk).update(status='terminated', terminated_on=self.today - timedelta(days=1))
        ds.contract_status_changed(c)
        left = WorkTask.objects.filter(deliverable__plan=plan, deliverable__due_date__gt=self.today).exclude(status='cancelled')
        self.assertEqual(left.count(), 0)

    def test_a_problem_in_the_studio_never_blocks_a_plan_change(self):
        d, _ = self.sent()
        with mock.patch.object(monthly, 'sync_links', side_effect=RuntimeError('boom')):
            ds.reschedule(d.pk, self.u['manager'], new_date=self.today + timedelta(days=9), reason='Client asked for a later date')
        d.refresh_from_db()
        self.assertEqual(d.due_date, self.today + timedelta(days=9))

    def test_the_sweep_catches_anything_missed(self):
        d, task = self.sent()
        Deliverable.objects.filter(pk=d.pk).update(due_date=self.today + timedelta(days=20))
        self.assertEqual(monthly.sync_links(), 1)
        self.assertEqual(monthly.sync_links(), 0)


# =========================================================== packages follow the agreement

class PackageContractTests(MonthlyBase):
    def test_a_package_can_follow_the_agreement_and_end_with_it(self):
        c = self.contract()
        p = self.package('creative', monthly=2, contract=c)
        Contract.objects.filter(pk=c.pk).update(status='terminated', terminated_on=self.today)
        ds.contract_status_changed(c)
        p.refresh_from_db()
        self.assertEqual((p.is_active, p.ends_on), (False, self.today))

    def test_a_renewal_takes_the_package_with_it(self):
        old, new = self.contract(), self.contract()
        p = self.package('creative', monthly=2, contract=old)
        ds.carry_forward(old.delivery_plan, Contract.objects.create(client=self.client_obj, owner=self.u['manager'], title='Renewal', start_date=self.today,
                                                                     end_date=self.today + timedelta(days=300)), self.u['manager'])
        p.refresh_from_db()
        self.assertNotEqual(p.contract_id, old.pk)
        self.assertTrue(p.is_active)

    def test_another_clients_agreement_is_refused(self):
        c = self.contract()
        with self.assertRaises(svc.WorkError):
            from crm.modules.studio import packages
            packages.save_package(actor=self.u['owner'], client=self.other_client, category='creative', contract=c)

    def test_the_page_links_the_current_agreement(self):
        c = self.contract()
        self.login('owner')
        self.client.post(reverse('crm:studio_packages'), {'client': self.client_obj.pk, 'category': 'creative', 'monthly_quantity': '4', 'follow_contract': '1'})
        self.assertEqual(WorkPackage.objects.get().contract_id, c.pk)
        self.assertContains(self.client.get(reverse('crm:studio_packages')), 'Follows agreement')


# =========================================================== escalations

class EscalationTests(MonthlyBase):
    def late(self, days=3):
        task = self.request().tasks.get()
        WorkTask.objects.filter(pk=task.pk).update(deadline=india.today() - timedelta(days=days))
        return task

    def test_late_work_is_raised_once_with_an_owner_and_the_supervisor_is_told(self):
        task = self.late()
        self.assertGreaterEqual(monthly.escalate(), 1)
        exc = OperationalException.objects.get(kind='work_late', status='open')
        self.assertEqual((exc.severity, exc.owner_id, exc.client_id), ('warning', self.u['sales'].pk, self.client_obj.pk))
        self.assertTrue(Notification.objects.filter(user=self.supervisor, event_type='work_escalation').exists())
        self.assertIn('Told:', task.events.get(kind='escalation').summary)
        self.assertEqual(monthly.escalate(), 0)
        self.assertEqual(OperationalException.objects.filter(kind='work_late').count(), 1)

    def test_it_gets_worse_and_reaches_the_owners(self):
        task = self.late(3)
        monthly.escalate()
        WorkTask.objects.filter(pk=task.pk).update(deadline=india.today() - timedelta(days=6))
        self.assertEqual(monthly.escalate(), 1)
        self.assertEqual(OperationalException.objects.get(kind='work_late', status='open').severity, 'critical')
        self.assertTrue(Notification.objects.filter(user=self.u['owner'], event_type='work_escalation', title__startswith='Now critical').exists())

    def test_it_closes_by_itself_when_the_problem_is_gone(self):
        task = self.late()
        monthly.escalate()
        svc.transition(task, 'cancelled', self.u['sales'], reason='No longer needed')
        monthly.escalate()
        self.assertEqual(OperationalException.objects.get(kind='work_late').status, 'resolved')

    def test_work_nobody_took_a_silent_client_and_an_old_extra_are_all_raised(self):
        unclaimed = self.request().tasks.get()
        WorkTask.objects.filter(pk=unclaimed.pk).update(created_at=timezone.now() - timedelta(hours=30))
        silent = self.to_client(self.tasks(self.submit(n=1))[0])
        WorkTask.objects.filter(pk=silent.pk).update(client_wait_since=timezone.now() - timedelta(days=9), deadline=None)
        self.package('creative', monthly=1)
        self.request(), self.request()
        WorkExtra.objects.update(created_at=timezone.now() - timedelta(days=5))
        monthly.escalate()
        kinds = set(OperationalException.objects.filter(status='open').values_list('kind', flat=True))
        self.assertTrue({'work_unassigned', 'work_client_silent', 'work_extra_open'} <= kinds, kinds)

    def test_a_forgotten_live_ad_is_raised(self):
        task, who = self.working('advertisement')
        ad = ads.set_status(ads.create(task, who, name='Old ad', platform='meta', objective='leads'), who, 'live')
        AdRecord.objects.filter(pk=ad.pk).update(went_live_at=timezone.now() - timedelta(days=20))
        monthly.escalate()
        self.assertTrue(OperationalException.objects.filter(kind='ad_unattended', status='open').exists())
        ads.check_in(ad, who, results='on_target', cost='as_planned', reach='good', verdict='continue')
        monthly.escalate()
        self.assertFalse(OperationalException.objects.filter(kind='ad_unattended', status='open').exists())

    def test_a_dismissed_one_is_not_raised_again_straight_away(self):
        self.late()
        monthly.escalate()
        ops.dismiss(OperationalException.objects.get(kind='work_late'), self.u['owner'], 'Agreed with the client to deliver next week')
        monthly.escalate()
        self.assertFalse(OperationalException.objects.filter(kind='work_late', status='open').exists())

    def test_what_was_done_is_written_on_the_record(self):
        task = self.late()
        monthly.escalate()
        exc = OperationalException.objects.get(kind='work_late')
        self.login('sales')
        page = self.client.get(reverse('crm:studio_escalations'))
        self.assertContains(page, task.number)
        r = self.client.post(reverse('crm:studio_escalations'), {'escalation': exc.pk, 'text': 'Called the designer, ready tomorrow'})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(task.events.filter(kind='escalation_note').exists())
        self.assertContains(self.client.get(reverse('crm:studio_escalations')), 'ready tomorrow')
        exc.refresh_from_db()
        self.assertEqual(exc.status, 'open')                                       # a note does not make the problem go away

    def test_who_may_see_and_act(self):
        task = self.late()
        monthly.escalate()
        exc = OperationalException.objects.get(kind='work_late')
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_escalations')).status_code, 403)
        self.assertEqual(self.web(self.fresh(self.designer)).get(reverse('crm:studio_escalations')).status_code, 403)
        self.assertEqual(self.web(self.fresh(self.supervisor)).get(reverse('crm:studio_escalations')).status_code, 200)
        with self.assertRaises(PermissionDenied):
            monthly.record_action(exc, self.fresh(self.designer), 'I will look at it')
        self.assertEqual(monthly.escalations_for(self.u['sales_b']), [])          # not their client


# =========================================================== the client's month

class ReportTests(MonthlyBase):
    def a_month(self):
        d = self.promise()
        task = svc.send_deliverable_to_studio(d, self.u['owner'])
        svc.assign(task, self.designer, self.u['sales'])
        svc.transition(task, 'editing', self.fresh(self.designer))
        svc.upload_version(task, self.fresh(self.designer), photo('m.jpg', color=(2, 2, 2)), send_for_review=True)
        release.record_qa(task, self.u['sales'], {i.pk: (True, '') for i in release.items_for(task.category)})
        svc.transition(task, 'client_review', self.u['sales'])
        svc.approve(task, self.client_user)
        pub = release.schedule(task, self.u['sales'], channel='instagram')
        release.mark_published(pub, self.u['sales'], url='https://instagram.com/p/month')
        svc.transition(task, 'delivered', self.u['owner'])
        return task

    def test_the_studio_part_of_the_month_is_counted(self):
        self.a_month()
        m = monthly.studio_month(self.client_obj, india.today())
        self.assertEqual((m['received'], m['delivered'], len(m['published'])), (1, 1, 1))

    def test_a_quiet_month_has_no_studio_section(self):
        self.assertIsNone(monthly.studio_month(self.client_obj, date(2020, 1, 1)))
        self.assertEqual(monthly.studio_month_lines(self.client_obj, date(2020, 1, 1)), [])

    def test_the_summary_page_and_email_include_it_without_internal_money_or_advice(self):
        self.a_month()
        task, who = self.working('advertisement')
        ad = ads.set_status(ads.create(task, who, name='Report ad', platform='meta', objective='leads', budget='98765'), who, 'live')
        ads.check_in(ad, who, results='above', cost='lower', reach='high', verdict='scale', note='Internal: push more')
        self.login('owner')
        page = self.client.get(reverse('crm:client_deliverables', args=[self.client_obj.pk]))
        self.assertContains(page, 'Studio work')
        self.assertContains(page, 'https://instagram.com/p/month')
        text = '\n'.join(monthly.studio_month_lines(self.client_obj, india.today()))
        self.assertIn('Report ad', text)
        self.assertIn('Above the target', text)
        for secret in ('98765', '98,765', 'push more', 'Spend more'):
            self.assertNotIn(secret, text)
        from crm.modules.deliverables import views as dv
        email = dv._summary_text(self.client_obj, india.today().replace(day=1), ds.month_summary(self.client_obj, india.today().replace(day=1)))
        self.assertIn('Studio work this month', email)

    def test_the_account_owner_is_reminded_early_in_the_month_until_it_is_sent(self):
        plan = self.plan()
        plan.__class__.objects.filter(pk=plan.pk).update(effective_from=date(2026, 1, 1))
        with mock.patch.object(monthly.india, 'today', return_value=date(2027, 1, 2)):
            self.assertEqual(monthly.report_reminders(), 1)
            self.assertEqual(monthly.report_reminders(), 0)                    # once for that month
        note = Notification.objects.get(event_type='client_report_due')
        self.assertEqual(note.user_id, plan.account_owner_id)
        with mock.patch.object(monthly.india, 'today', return_value=date(2027, 2, 15)):
            self.assertEqual(monthly.report_reminders(), 0)                    # not late in the month

    def test_no_reminder_once_it_was_sent(self):
        plan = self.plan()
        plan.__class__.objects.filter(pk=plan.pk).update(effective_from=date(2026, 1, 1))
        AuditLog.objects.create(action='deliverables.summary_sent', object_type='client', object_id=str(self.client_obj.pk), created_at=timezone.now())
        first_of_this_month = india.today().replace(day=2)
        with mock.patch.object(monthly.india, 'today', return_value=first_of_this_month):
            self.assertEqual(monthly.report_reminders(), 0)


# =========================================================== files on a new request

class RequestAttachmentTests(MonthlyBase):
    def test_a_video_and_a_document_can_be_attached_to_a_new_request(self):
        req = self.request(photos=[photo('ref.jpg'), mp4('sample.mp4'), pdf('brief.pdf')])
        task = req.tasks.get()
        self.assertEqual(sorted(v.media for v in task.versions.all()), ['document', 'image', 'video'])
        self.assertTrue(all(v.kind == 'reference' and v.client_visible for v in task.versions.all()))
        self.assertEqual([v.number for v in task.versions.order_by('number')], [1, 2, 3])

    def test_a_bad_file_stops_the_request_and_nothing_is_created(self):
        before = WorkTask.objects.count()
        for bad in (SimpleUploadedFile('fake.mp4', b'not a video at all'), SimpleUploadedFile('run.exe', b'MZ\x90\x00' + b'0' * 20)):
            with self.assertRaises(storage.WorkFileError, msg=bad.name):
                self.request(photos=[bad])
        self.assertEqual(WorkTask.objects.count(), before)

    def test_the_form_accepts_them(self):
        c = self.web(self.client_user)
        r = c.post(reverse('crm:studio_new_form', args=['creative']),
                   {'title': 'With files', 'description': 'A poster for the sale with these samples', 'priority': 'normal', 'b_creative_type': 'Poster',
                    'reference_photos': [mp4('a.mp4'), pdf('b.pdf')]})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(WorkTask.objects.get(title='With files').versions.count(), 2)


class AdListTests(MonthlyBase):
    def test_the_lists_behind_the_dashboard_cards(self):
        task, who = self.working('advertisement')
        a = ads.set_status(ads.create(task, who, name='Good ad', platform='meta', objective='leads'), who, 'live')
        b = ads.set_status(ads.create(task, who, name='Weak ad', platform='meta', objective='leads'), who, 'live')
        ads.check_in(a, who, results='above', cost='lower', reach='high', verdict='continue')
        ads.check_in(b, who, results='far_below', cost='higher', reach='low', verdict='adjust')
        self.login('owner')
        live = self.client.get(reverse('crm:studio_ads'))
        self.assertContains(live, 'Good ad')
        self.assertContains(live, 'Weak ad')
        below = self.client.get(reverse('crm:studio_ads') + '?show=below')
        self.assertContains(below, 'Weak ad')
        self.assertNotContains(below, 'Good ad')
        self.assertEqual(self.client.get(reverse('crm:studio_ads') + '?show=check').status_code, 200)
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_ads')).status_code, 403)
        cards = {x.key: x for x in self.client.get(reverse('crm:dashboard_studio')).context['cards']}
        for key in ('ads_live', 'ads_check', 'ads_below', 'escalations'):
            self.assertTrue(cards[key].href, key)
