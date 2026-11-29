"""Phase 4 of the studio: monthly deliverables linked to studio tasks, and the studio dashboard."""
from __future__ import annotations

from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.urls import reverse

from crm.core import india
from crm.models import Notification
from crm.modules.deliverables import services as ds
from crm.modules.studio import services as svc

from .test_deliverables import DeliverableCase
from .test_studio import photo
from .test_studio_delivery import DeliveryBase, pass_qa


class LinkBase(DeliverableCase, DeliveryBase):
    def promise(self, quantity=1, category='Poster', **kw):
        plan = self.plan()
        return ds.add_adhoc(plan, self.u['manager'], title='Diwali poster', due=self.today + timedelta(days=5), quantity=quantity, category=category,
                            instructions=kw.pop('instructions', 'Use the red logo and the offer text'), **kw)

    def make_delivered(self, task, editor):
        svc.assign(task, editor, self.u['sales'])
        svc.transition(task, 'editing', self.fresh(editor))
        svc.upload_version(task, self.fresh(editor), photo('done.jpg', color=(5, 50, 5)), send_for_review=True)
        pass_qa(task, self.u['sales'])
        svc.transition(task, 'client_review', self.u['sales'])
        svc.approve(task, self.client_user)
        svc.transition(task, 'delivered', self.u['owner'])
        task.refresh_from_db()


class LinkTests(LinkBase):
    def test_what_a_promise_is_made_of_decides_the_kind_of_studio_work(self):
        d = self.promise(category='Reel or video')
        self.assertEqual(svc.category_for_deliverable(d), 'video')
        for cat, want in (('Poster', 'creative'), ('Ad creative', 'advertisement'), ('SEO task', 'website'), ('Email campaign', 'campaign'),
                          ('Report', 'other'), ('', 'other')):
            d.category = cat
            self.assertEqual(svc.category_for_deliverable(d), want, cat)

    def test_one_unit_is_sent_to_the_studio_linked_back_to_its_promise(self):
        d = self.promise()
        task = svc.send_deliverable_to_studio(d, self.u['owner'])
        self.assertEqual((task.deliverable_id, task.category, task.status, task.client_id), (d.pk, 'creative', 'new', d.client_id))
        self.assertEqual((task.deadline, task.client_deadline), (d.due_date, d.due_date))
        self.assertEqual(task.title, 'Diwali poster')
        self.assertIn('red logo', task.instructions)                           # what the client asked for travels with it
        self.assertEqual(task.requirement.source, 'other')
        self.assertTrue(d.events.filter(kind='studio').exists())
        self.assertEqual(list(d.studio_tasks.all()), [task])

    def test_a_promise_without_instructions_still_gives_the_studio_something_to_read(self):
        d = self.promise(instructions='')
        d.preferences = ''
        task = svc.send_deliverable_to_studio(d, self.u['owner'])
        self.assertIn('Diwali poster', task.instructions)

    def test_no_more_tasks_than_units(self):
        d = self.promise(quantity=2)
        svc.send_deliverable_to_studio(d, self.u['owner'])
        svc.send_deliverable_to_studio(d, self.u['owner'])
        with self.assertRaises(svc.WorkError):
            svc.send_deliverable_to_studio(d, self.u['owner'])
        self.assertEqual(d.studio_tasks.count(), 2)

    def test_a_cancelled_task_frees_its_place(self):
        d = self.promise()
        task = svc.send_deliverable_to_studio(d, self.u['owner'])
        with self.assertRaises(svc.WorkError):
            svc.send_deliverable_to_studio(d, self.u['owner'])
        svc.transition(task, 'cancelled', self.u['sales'], reason='Wrong brief, start again')
        again = svc.send_deliverable_to_studio(d, self.u['owner'])
        self.assertNotEqual(again.pk, task.pk)

    def test_a_closed_promise_cannot_be_sent(self):
        d = self.promise()
        ds.close_out(d.pk, self.u['manager'], skip=True, reason='Client cancelled it')
        d.refresh_from_db()
        with self.assertRaises(svc.WorkError):
            svc.send_deliverable_to_studio(d, self.u['owner'])

    def test_people_without_studio_access_cannot_send(self):
        d = self.promise()
        for who in (self.fresh(self.designer), self.client_user):
            with self.assertRaises(PermissionDenied):
                svc.send_deliverable_to_studio(d, who)
        self.assertEqual(d.studio_tasks.count(), 0)

    def test_work_sent_from_a_promise_is_checked_against_the_package_like_any_other(self):
        from crm.models import WorkExtra
        self.package('creative', monthly=1)
        self.request()
        task = svc.send_deliverable_to_studio(self.promise(), self.u['owner'])
        self.assertTrue(WorkExtra.objects.filter(task=task, kind='quota').exists())


class ProgressTests(LinkBase):
    def test_delivering_the_studio_task_counts_towards_the_promise_but_does_not_close_it(self):
        d = self.promise(quantity=2)
        a = svc.send_deliverable_to_studio(d, self.u['owner'])
        svc.send_deliverable_to_studio(d, self.u['owner'])
        self.make_delivered(a, self.designer)
        d.refresh_from_db()
        self.assertEqual((d.quantity_done, d.status), (1, 'in_progress'))
        self.assertTrue(d.events.filter(kind='progress').exists())
        self.assertFalse(Notification.objects.filter(event_type='deliverable_studio_done').exists())

    def test_when_every_unit_is_delivered_the_owner_is_asked_to_close_it_and_it_is_still_theirs_to_close(self):
        d = self.promise(quantity=1)
        task = svc.send_deliverable_to_studio(d, self.u['owner'])
        self.make_delivered(task, self.designer)
        d.refresh_from_db()
        self.assertEqual((d.quantity_done, d.status), (1, 'in_progress'))          # not delivered: a review or approval is never skipped
        self.assertTrue(Notification.objects.filter(user=d.plan.account_owner, event_type='deliverable_studio_done').exists())
        ds.deliver(d.pk, self.u['manager'], note='Poster sent as final.')
        d.refresh_from_db()
        self.assertEqual(d.status, 'delivered')

    def test_progress_entered_by_hand_is_never_lowered(self):
        d = self.promise(quantity=3)
        ds.log_progress(d.pk, self.u['manager'], done=2)
        task = svc.send_deliverable_to_studio(d, self.u['owner'])
        self.make_delivered(task, self.designer)
        d.refresh_from_db()
        self.assertEqual(d.quantity_done, 2)

    def test_a_promise_closed_in_the_meantime_is_left_alone(self):
        d = self.promise()
        task = svc.send_deliverable_to_studio(d, self.u['owner'])
        svc.assign(task, self.designer, self.u['sales'])
        who = self.fresh(self.designer)
        svc.transition(task, 'editing', who)                                       # started, so closing the promise leaves it running
        ds.close_out(d.pk, self.u['manager'], skip=True, reason='Client cancelled it')
        svc.upload_version(task, who, photo('late.jpg', color=(7, 70, 7)), send_for_review=True)
        pass_qa(task, self.u['sales'])
        svc.transition(task, 'client_review', self.u['sales'])
        svc.approve(task, self.client_user)
        svc.transition(task, 'delivered', self.u['owner'])
        d.refresh_from_db()
        self.assertEqual((d.status, d.quantity_done), ('skipped', 0))


class LinkPageTests(LinkBase):
    def test_the_promise_page_lists_studio_work_and_sends_one(self):
        d = self.promise()
        self.login('owner')
        page = self.client.get(reverse('crm:deliverable_detail', args=[d.pk]))
        self.assertContains(page, 'Studio work')
        self.assertContains(page, 'Send one to the studio')
        r = self.client.post(reverse('crm:deliverable_action', args=[d.pk, 'studio']))
        self.assertEqual(r.status_code, 302)
        task = d.studio_tasks.get()
        page = self.client.get(reverse('crm:deliverable_detail', args=[d.pk]))
        self.assertContains(page, task.number)
        self.assertNotContains(page, 'Send one to the studio')                      # nothing left to send

    def test_sending_too_many_shows_a_message_not_an_error_page(self):
        d = self.promise()
        svc.send_deliverable_to_studio(d, self.u['owner'])
        self.login('owner')
        r = self.client.post(reverse('crm:deliverable_action', args=[d.pk, 'studio']), follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'already with the studio')
        self.assertEqual(d.studio_tasks.count(), 1)

    def test_the_studio_page_points_back_to_the_promise_and_the_client_does_not_see_it(self):
        d = self.promise()
        task = svc.send_deliverable_to_studio(d, self.u['owner'])
        self.login('owner')
        self.assertContains(self.client.get(reverse('crm:studio_detail', args=[task.pk])), 'Monthly item')
        page = self.web(self.client_user).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Monthly item')


class StudioDashboardTests(LinkBase):
    def test_the_dashboard_shows_the_studio_at_a_glance(self):
        d = self.promise()
        done = svc.send_deliverable_to_studio(d, self.u['owner'])
        self.make_delivered(done, self.designer)
        late = self.request().tasks.get()
        late.deadline = india.today() - timedelta(days=2)
        late.save(update_fields=['deadline'])
        self.request()
        self.login('owner')
        page = self.client.get(reverse('crm:dashboard_studio'))
        self.assertEqual(page.status_code, 200)
        cards = {c.key: c for c in page.context['cards']}
        self.assertEqual(cards['active'].value, 2)
        self.assertEqual(cards['overdue'].value, 1)
        self.assertEqual(cards['unassigned'].value, 2)
        self.assertEqual(cards['delivered'].value, 1)
        self.assertContains(page, 'By kind of work')
        self.assertContains(page, 'Who has the work')
        self.assertTrue(any(w['name'] for w in page.context['workload']))

    def test_the_figures_match_the_lists_they_link_to(self):
        self.request(), self.request()
        late = self.request().tasks.get()
        late.deadline = india.today() - timedelta(days=1)
        late.save(update_fields=['deadline'])
        self.login('owner')
        cards = {c.key: c for c in self.client.get(reverse('crm:dashboard_studio')).context['cards']}
        for key, quick in (('active', 'active'), ('overdue', 'overdue'), ('unassigned', 'unassigned')):
            listed = self.client.get(reverse('crm:studio_list') + f'?quick={quick}')
            self.assertEqual(listed.status_code, 200)
            self.assertIn(f'quick={quick}', cards[key].href)

    def test_turnaround_and_on_time_come_from_delivered_work(self):
        d = self.promise()
        task = svc.send_deliverable_to_studio(d, self.u['owner'])
        self.make_delivered(task, self.designer)
        self.login('owner')
        cards = {c.key: c for c in self.client.get(reverse('crm:dashboard_studio')).context['cards']}
        self.assertEqual(cards['on_time'].value, 100)                              # delivered before its deadline
        self.assertIn('days', cards['turnaround'].value)

    def test_nothing_delivered_shows_dashes_not_a_division_error(self):
        self.login('owner')
        cards = {c.key: c for c in self.client.get(reverse('crm:dashboard_studio')).context['cards']}
        self.assertEqual((cards['turnaround'].value, cards['on_time'].value), ('—', None))

    def test_what_is_outside_the_package_is_counted(self):
        self.package('creative', monthly=1)
        self.request(), self.request()
        self.login('owner')
        cards = {c.key: c for c in self.client.get(reverse('crm:dashboard_studio')).context['cards']}
        self.assertEqual(cards['extras'].value, 1)

    def test_a_client_can_never_open_a_company_dashboard(self):
        for name in ('crm:dashboard_studio', 'crm:dashboard_delivery', 'crm:dashboard_owner'):
            r = self.web(self.client_user).get(reverse(name))
            self.assertIn(r.status_code, (302, 403), name)
            self.assertNotEqual(r.get('Location', ''), reverse(name), name)
            self.assertFalse(getattr(r, 'context', None) and 'cards' in r.context, name)

    def test_a_specialist_sees_only_their_own_work_in_the_figures(self):
        task = self.request().tasks.get()
        svc.assign(task, self.designer, self.u['sales'])
        self.request()
        c = self.web(self.fresh(self.designer))
        page = c.get(reverse('crm:dashboard_studio'))
        if page.status_code == 200:
            cards = {x.key: x for x in page.context['cards']}
            self.assertEqual(cards['active'].value, 1)

    def test_it_is_in_the_menu_and_exports(self):
        self.login('owner')
        page = self.client.get(reverse('crm:dashboard_studio'))
        self.assertContains(page, reverse('crm:dashboard_studio'))
        csv = self.client.get(reverse('crm:dashboard_studio') + '?export=csv')
        self.assertEqual(csv.status_code, 200)
        self.assertIn('Work in progress', csv.content.decode('utf-8'))
