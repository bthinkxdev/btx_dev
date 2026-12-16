"""My tasks: short ids, a supervisor approving a new task, reassigning, and knowing what is new, changed and opened."""
from __future__ import annotations

from datetime import timedelta
from importlib import import_module

from django.apps import apps as django_apps
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils import timezone

from crm.core import permissions
from crm.models import DocumentSequence, Notification, Requirement, WorkEvent, WorkSeen, WorkTask
from crm.modules.studio import services as svc

from .test_task_centre import TaskCentreBase


class InboxBase(TaskCentreBase):
    def quick(self, actor=None, to=None, title='Change the banner', **extra):
        actor = actor or self.sales
        r = self.web(actor).post(reverse('crm:studio_new'), {'from': 'mine', 'title': title, 'assignee': str((to or self.dev).pk), **extra})
        self.assertEqual(r.status_code, 302, r.content[:500])
        return WorkTask.objects.filter(title=title).first()

    def act(self, user, task, verb, **data):
        return self.web(user).post(reverse('crm:studio_action', args=[task.pk, verb]), data)

    def mine(self, user, tab):
        r = self.web(user).get(reverse('crm:studio_mine'), {'tab': tab})
        self.assertEqual(r.status_code, 200)
        return {t.pk: t for t in r.context['tasks']}

    def fresh(self, task):
        return WorkTask.objects.get(pk=task.pk)


class ShortIdTests(InboxBase):
    def test_ids_start_at_111_and_count_up(self):
        self.assertEqual([self.quick(title=f'Task {i}').number for i in range(3)], ['#111', '#112', '#113'])

    def test_a_task_that_could_not_be_created_does_not_use_up_a_number(self):
        with self.assertRaises(svc.WorkError):
            self.internal(assignee=self.u['finance'])
        self.assertEqual(self.quick().number, '#111')

    def test_the_migration_renumbers_old_tasks_in_order_and_keeps_counting(self):
        a, b = self.internal(), self.website()
        WorkTask.objects.filter(pk=a.pk).update(number='TSK-0001')
        WorkTask.objects.filter(pk=b.pk).update(number='IMG-0007')
        WorkSeen.objects.all().delete()
        DocumentSequence.objects.filter(doc_type='TASKID').delete()
        import_module('crm.migrations.0035_task_ids_and_approval').forwards(django_apps, None)
        self.assertEqual((self.fresh(a).number, self.fresh(b).number), ('#111', '#112'))
        self.assertTrue(WorkEvent.objects.filter(task=b, summary='Its number changed from IMG-0007 to #112.').exists())
        self.assertEqual(svc.unseen_count(self.dev), 0)            # work already going on is not suddenly "new"
        self.assertEqual(self.quick().number, '#113')


class CreationApprovalTests(InboxBase):
    def test_the_assignee_has_it_at_once_but_cannot_start_until_a_supervisor_approves(self):
        task = self.quick()
        self.assertTrue(task.awaiting_ok)
        self.assertIn(task.pk, self.mine(self.dev, 'to_me'))
        for to in ('editing', 'internal_review'):
            with self.assertRaisesMessage(svc.WorkError, 'waiting for a supervisor'):
                svc.transition(task, to, self.dev, note='All of it is done')
        svc.approve_creation(task, self.supervisor)
        svc.transition(task, 'editing', self.dev)
        self.assertEqual(self.status(task), 'editing')

    def test_supervisors_are_told_and_so_is_the_assignee_when_it_is_approved(self):
        task = self.quick()
        self.assertTrue(Notification.objects.filter(user=self.supervisor, event_type='work_creation').exists())
        svc.approve_creation(task, self.supervisor)
        self.assertTrue(Notification.objects.filter(user=self.dev, event_type='work_creation_approved').exists())
        self.assertTrue(Notification.objects.filter(user=self.sales, event_type='work_creation_approved').exists())

    def test_only_a_supervisor_or_an_owner_can_approve_or_decline(self):
        task = self.quick()
        for user in (self.sales, self.dev, self.u['manager'], self.u['pm']):
            permissions.clear_cache(user)
            with self.assertRaises(PermissionDenied):
                svc.approve_creation(task, user)
            with self.assertRaises(PermissionDenied):
                svc.decline_creation(task, user, 'I do not like it')
        svc.approve_creation(task, self.owner)
        self.assertFalse(self.fresh(task).awaiting_ok)

    def test_declining_needs_a_reason_and_cancels_the_task(self):
        task = self.quick()
        with self.assertRaises(svc.WorkError):
            svc.decline_creation(task, self.supervisor, '')
        svc.decline_creation(task, self.supervisor, 'We did this last week')
        self.assertEqual(self.status(task), 'cancelled')
        self.assertTrue(WorkEvent.objects.filter(task=task, reason='We did this last week').exists())
        self.assertNotIn(task.pk, self.mine(self.supervisor, 'approve'))

    def test_a_declined_task_that_is_reopened_asks_again(self):
        task = self.quick()
        svc.decline_creation(task, self.supervisor, 'Not now')
        svc.transition(task, 'new', self.sales)
        self.assertTrue(self.fresh(task).awaiting_ok)

    def test_what_a_supervisor_or_owner_creates_needs_no_approval(self):
        self.assertFalse(self.quick(actor=self.supervisor, title='From Veena').awaiting_ok)
        self.assertFalse(self.quick(actor=self.owner, title='From the owner').awaiting_ok)

    def test_the_full_form_asks_for_approval_too(self):
        r = self.web(self.sales).post(reverse('crm:studio_new_form', args=['other']), {
            'client': 'none', 'title': 'From the long form', 'description': 'Something the team has to get done', 'priority': 'normal'})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(WorkTask.objects.get(title='From the long form').awaiting_ok)

    def test_a_clients_own_request_does_not_wait_for_this(self):
        req = svc.create_requirement(client=None, actor=self.client_user, category='other', title='A new flyer',
                                     description='We would like a new flyer for the shop', skip_brief=True, ask_ok=True)
        self.assertFalse(req.tasks.get().awaiting_ok)

    def test_a_supervisor_stepping_in_counts_as_approving(self):
        task = self.quick()
        svc.intervene(task, 'editing', self.supervisor, reason='Urgent, start now')
        self.assertFalse(self.fresh(task).awaiting_ok)

    def test_the_task_page_shows_the_right_buttons(self):
        task = self.quick()
        sup = self.web(self.supervisor).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertEqual([s['verb'] for s in sup.context['steps']], ['approve_task', 'decline_task'])
        dev = self.web(self.dev).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertEqual(dev.context['steps'], [])
        self.assertContains(dev, 'waiting for a supervisor to approve it')

    def test_it_is_in_the_supervisors_to_approve_list_with_an_approve_button(self):
        task = self.quick()
        row = self.mine(self.supervisor, 'approve')[task.pk]
        self.assertEqual([s['verb'] for s in row.row_steps], ['approve_task', 'decline_task'])


class ReassignTests(InboxBase):
    def test_a_supervisor_moves_it_to_someone_else_and_it_changes_hands_at_once(self):
        task = self.quick()
        svc.approve_creation(task, self.supervisor)
        self.act(self.supervisor, task, 'assign', assignee=str(self.u['sales_b'].pk))
        permissions.clear_cache(self.u['sales_b'])
        self.assertIn(task.pk, self.mine(self.u['sales_b'], 'to_me'))
        self.assertNotIn(task.pk, self.mine(self.dev, 'to_me'))
        t = self.fresh(task)
        self.assertEqual(t.assigned_by_id, self.supervisor.pk)

    def test_reassigning_a_task_that_is_waiting_approves_it(self):
        task = self.quick()
        svc.assign(task, self.u['manager'], self.supervisor)
        self.assertFalse(self.fresh(task).awaiting_ok)
        self.assertTrue(WorkEvent.objects.filter(task=task, kind='creation_approved').exists())

    def test_the_creator_reassigning_does_not_approve_it(self):
        task = self.quick()
        svc.assign(task, self.u['manager'], self.sales)
        self.assertTrue(self.fresh(task).awaiting_ok)

    def test_any_task_can_go_to_anyone_on_the_team_whatever_its_type(self):
        task = self.website()
        self.assertTrue(svc.assignable(self.sales, task).filter(pk=self.u['sales_b'].pk).exists())
        self.assertFalse(svc.assignable(self.sales, task).filter(pk=self.u['finance'].pk).exists())
        svc.assign(task, self.u['sales_b'], self.sales)
        self.assertEqual(self.fresh(task).assignee_id, self.u['sales_b'].pk)

    def test_someone_who_only_does_the_work_cannot_hand_it_on(self):
        task = self.quick()
        with self.assertRaises(PermissionDenied):
            svc.assign(task, self.u['sales'], self.dev)


class NewUpdatedOpenedTests(InboxBase):
    def open(self, user, task):
        self.assertEqual(self.web(user).get(reverse('crm:studio_detail', args=[task.pk])).status_code, 200)

    def test_it_is_new_until_the_assignee_opens_it(self):
        task = self.quick()
        self.assertTrue(self.mine(self.dev, 'to_me')[task.pk].is_new)
        self.assertEqual(svc.unseen_count(self.dev), 1)
        self.open(self.dev, task)
        self.assertFalse(self.mine(self.dev, 'to_me')[task.pk].is_new)
        self.assertEqual(svc.unseen_count(self.dev), 0)

    def test_looking_at_the_list_is_not_opening_the_task(self):
        task = self.quick()
        self.mine(self.dev, 'to_me')
        self.assertTrue(self.mine(self.dev, 'to_me')[task.pk].is_new)

    def test_whoever_gave_it_out_sees_whether_it_was_opened(self):
        task = self.quick()
        self.assertIsNone(self.mine(self.sales, 'by_me')[task.pk].opened_at)
        self.open(self.dev, task)
        self.assertIsNotNone(self.mine(self.sales, 'by_me')[task.pk].opened_at)

    def test_somebody_else_opening_it_does_not_count(self):
        task = self.quick()
        self.open(self.supervisor, task)
        self.assertIsNone(self.mine(self.sales, 'by_me')[task.pk].opened_at)

    def test_opening_is_written_in_the_history_once(self):
        task = self.quick()
        self.open(self.dev, task)
        self.open(self.dev, task)
        self.assertEqual(WorkEvent.objects.filter(task=task, kind='opened').count(), 1)

    def test_opening_does_not_make_it_look_updated_to_others(self):
        task = self.quick()
        self.open(self.dev, task)
        self.assertFalse(self.mine(self.sales, 'by_me')[task.pk].is_updated)

    def test_a_status_change_shows_as_updated_until_it_is_looked_at(self):
        task = self.quick()
        svc.approve_creation(task, self.supervisor)
        self.open(self.sales, task)
        self.open(self.dev, task)
        svc.transition(task, 'editing', self.dev)
        row = self.mine(self.sales, 'by_me')[task.pk]
        self.assertTrue(row.is_updated)
        self.assertIn('In progress', row.last_event.summary)
        self.open(self.sales, task)
        self.assertFalse(self.mine(self.sales, 'by_me')[task.pk].is_updated)

    def test_it_is_new_again_for_someone_who_gets_it_back(self):
        task = self.quick()
        self.open(self.dev, task)
        svc.assign(task, self.u['manager'], self.supervisor)
        svc.assign(task, self.dev, self.supervisor)
        row = self.mine(self.dev, 'to_me')[task.pk]
        self.assertTrue(row.is_new)
        self.assertIsNone(self.mine(self.sales, 'by_me')[task.pk].opened_at)

    def test_your_own_task_to_yourself_is_not_new(self):
        task = self.quick(to=self.sales)
        self.assertFalse(self.mine(self.sales, 'to_me')[task.pk].is_new)


class MyTasksPageTests(InboxBase):
    def test_each_person_sees_what_is_theirs_and_what_they_gave_out(self):
        given = self.quick()
        kept = self.quick(to=self.sales, title='I will do this myself')
        other = self.quick(actor=self.supervisor, to=self.u['manager'], title='Nothing to do with sales')
        self.assertEqual(set(self.mine(self.sales, 'to_me')), {kept.pk})
        self.assertEqual(set(self.mine(self.sales, 'by_me')), {given.pk, kept.pk})
        self.assertEqual(set(self.mine(self.supervisor, 'by_me')), {other.pk})

    def test_only_a_supervisor_gets_the_to_approve_tab(self):
        r = self.web(self.sales).get(reverse('crm:studio_mine'), {'tab': 'approve'})
        self.assertNotEqual(r.context['tab'], 'approve')
        self.assertNotIn('approve', [k for k, _, _ in r.context['tabs']])

    def test_it_opens_on_approvals_when_some_are_waiting(self):
        self.quick()
        self.assertEqual(self.web(self.supervisor).get(reverse('crm:studio_mine')).context['tab'], 'approve')

    def test_finished_work_is_one_tap_away(self):
        task = self.quick(actor=self.supervisor)
        svc.transition(task, 'internal_review', self.dev, note='Banner is changed')
        svc.transition(task, 'approved', self.supervisor)
        self.assertNotIn(task.pk, self.mine(self.dev, 'to_me'))
        r = self.web(self.dev).get(reverse('crm:studio_mine'), {'tab': 'to_me', 'show': 'done'})
        self.assertEqual([t.pk for t in r.context['tasks']], [task.pk])

    def test_work_can_be_finished_from_the_row_and_you_stay_on_the_list(self):
        task = self.quick(actor=self.supervisor)
        verbs = [s['verb'] for s in self.mine(self.dev, 'to_me')[task.pk].row_steps]
        self.assertEqual(verbs, ['start', 'finish'])
        back = reverse('crm:studio_mine') + '?tab=to_me'
        r = self.act(self.dev, task, 'finish', note='Banner is changed', next=back)
        self.assertEqual(r['Location'], back)
        self.assertEqual(self.status(task), 'internal_review')

    def test_whoever_gave_it_out_is_not_offered_start_or_done(self):
        task = self.quick()
        svc.approve_creation(task, self.supervisor)
        self.assertEqual(self.mine(self.sales, 'by_me')[task.pk].row_steps, [])

    def test_the_way_back_cannot_be_pointed_at_another_site(self):
        task = self.quick(actor=self.supervisor)
        r = self.act(self.dev, task, 'start', next='https://example.com/')
        self.assertTrue(r['Location'].startswith(reverse('crm:studio_detail', args=[task.pk])))

    def test_a_short_title_is_enough_for_the_quick_form(self):
        self.assertIsNotNone(self.quick(title='Call Ravi'))

    def test_the_quick_form_needs_a_person(self):
        r = self.web(self.sales).post(reverse('crm:studio_new'), {'from': 'mine', 'title': 'For nobody', 'assignee': ''})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(WorkTask.objects.filter(title='For nobody').exists())

    def test_the_due_date_is_kept(self):
        day = timezone.localdate() + timedelta(days=3)
        self.assertEqual(self.quick(due=day.isoformat()).deadline, day)

    def test_people_who_cannot_create_get_no_quick_form(self):
        r = self.web(self.dev).get(reverse('crm:studio_mine'))
        self.assertNotContains(r, 'id="task-popup"')
        r = self.web(self.dev).post(reverse('crm:studio_new'), {'from': 'mine', 'title': 'Sneaky', 'assignee': str(self.sales.pk)})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(Requirement.objects.exists())

    def test_a_client_login_never_sees_this_page(self):
        r = self.web(self.client_user).get(reverse('crm:studio_mine'))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_mine_live')).status_code, 404)


class LiveTests(InboxBase):
    def stamp(self, user):
        return self.web(user).get(reverse('crm:studio_mine_live')).json()['v']

    def test_a_new_task_changes_what_the_open_page_is_told(self):
        before = self.stamp(self.dev)
        self.assertEqual(self.stamp(self.dev), before)
        self.quick()
        self.assertNotEqual(self.stamp(self.dev), before)

    def test_checking_for_new_tasks_is_not_counted_as_being_active(self):
        c = self.web(self.dev)
        s = c.session
        long_ago = timezone.now().timestamp() - 3600
        s['crm_last_activity'] = long_ago
        s.save()
        self.assertEqual(c.get(reverse('crm:studio_mine_live')).status_code, 200)
        self.assertEqual(c.session['crm_last_activity'], long_ago)
        c.get(reverse('crm:studio_mine'))
        self.assertGreater(c.session['crm_last_activity'], long_ago)
