"""The Task Centre: who can create a task, work with no client, meetings, the supervisor's approval, and the message people paste into WhatsApp."""
from __future__ import annotations

from datetime import timedelta
from importlib import import_module

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils import timezone

from crm.core import india, integrity, permissions
from crm.models import Notification, Requirement, Role, UserProfile, WorkTask
from crm.modules.studio import jobs, monthly, release
from crm.modules.studio import services as svc

from .base import PASSWORD
from .test_studio import StudioBase, photo


class TaskCentreBase(StudioBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.supervisor = get_user_model().objects.create_user('veena', 'veena@example.test', PASSWORD, first_name='Veena')
        UserProfile.objects.get_or_create(user=cls.supervisor)[0].roles.set([Role.objects.get(code='studio_supervisor')])

    def setUp(self):
        super().setUp()
        permissions.clear_cache(self.supervisor)
        self.sales, self.dev, self.owner = self.u['sales'], self.u['dev'], self.u['owner']

    def website(self, actor=None, needs_approval=True, assignee=None, **kw):
        req = svc.create_requirement(client=self.client_obj, actor=actor or self.sales, category='website', title='Festival theme for the home page',
                                     description='Change the home page to the Christmas theme', skip_brief=True, source='call',
                                     needs_approval=needs_approval, assignee=assignee or self.dev, **kw)
        return req.tasks.get()

    def internal(self, actor=None, needs_approval=True, assignee=None, **kw):
        req = svc.create_requirement(client=None, actor=actor or self.sales, category='other', title='Print new visiting cards',
                                     description='Order two hundred visiting cards for the team', needs_approval=needs_approval,
                                     assignee=assignee or self.dev, **kw)
        return req.tasks.get()

    def meeting(self, client=None, actor=None, assignee=None, when=None, **kw):
        req = svc.create_requirement(client=client, actor=actor or self.sales, category='meeting', title='Show the new catalogue',
                                     meeting_at=when or timezone.now() + timedelta(days=2), meeting_place='Office, Kochi',
                                     needs_approval=True, assignee=assignee or self.sales, **kw)
        return req.tasks.get()

    def status(self, task):
        return WorkTask.objects.get(pk=task.pk).status

    def to_internal_review(self, task):
        svc.transition(task, 'editing', self.dev)
        svc.upload_version(task, self.dev, photo('home.jpg'), send_for_review=True)
        if release.items_for(task.category).exists():
            release.record_qa(task, self.sales, {i.pk: (True, '') for i in release.items_for(task.category)})

    def to_supervisor(self, task):
        self.to_internal_review(task)
        svc.transition(task, 'supervisor_review', self.sales)


class WhoCanCreateTests(TaskCentreBase):
    def test_sales_executive_sales_manager_supervisor_and_manager_can_create_a_task(self):
        people = [self.sales, self.u['manager'], self.supervisor, self.u['pm'], self.owner]
        for i, user in enumerate(people):
            r = self.web(user).post(reverse('crm:studio_new_form', args=['other']), {
                'client': 'none', 'title': f'Task number {i}', 'description': 'Something the team has to get done this week', 'priority': 'normal'})
            self.assertEqual(r.status_code, 302, f'{user}: {r.content[:600]}')
            task = WorkTask.objects.get(title=f'Task number {i}')
            self.assertIsNone(task.client_id)
            self.assertEqual(task.coordinator_id, user.pk)

    def test_each_of_them_is_shown_the_form(self):
        for user in (self.sales, self.u['manager'], self.supervisor, self.u['pm'], self.owner):
            r = self.web(user).get(reverse('crm:studio_new'))
            self.assertContains(r, 'Our own team', msg_prefix=str(user))
            self.assertContains(r, 'Assign to', msg_prefix=str(user))

    def test_people_who_only_do_or_watch_the_work_cannot_create(self):
        for user in (self.dev, self.u['hr'], self.editor):
            self.assertEqual(self.web(user).get(reverse('crm:studio_new_form', args=['other'])).status_code, 403, str(user))
            with self.assertRaises(PermissionDenied):
                self.internal(actor=user)
        self.assertFalse(Requirement.objects.exists())

    def test_a_client_login_cannot_create_an_internal_task_or_a_meeting(self):
        c = self.web(self.client_user)
        self.assertEqual(c.get(reverse('crm:studio_new_form', args=['meeting'])).status_code, 404)
        self.assertNotContains(c.get(reverse('crm:studio_new')), 'Meeting')
        c.post(reverse('crm:studio_new_form', args=['other']), {'client': 'none', 'title': 'Sneaky', 'description': 'An internal task from a client login'})
        self.assertFalse(WorkTask.objects.filter(client__isnull=True).exists())

    def test_a_manager_can_open_what_they_raised_for_a_client_outside_their_team(self):
        task = self.website(actor=self.u['pm'])
        self.assertTrue(svc.tasks_for(self.u['pm']).filter(pk=task.pk).exists())


class WordingTests(TaskCentreBase):
    def test_where_it_came_from_is_shown_for_client_work_only(self):
        for task, shown in ((self.website(), True), (self.meeting(client=self.client_obj), False), (self.internal(), False)):
            r = self.web(self.owner).get(reverse('crm:studio_detail', args=[task.pk]))
            (self.assertContains if shown else self.assertNotContains)(r, 'Came from')


class AssigningTests(TaskCentreBase):
    def test_a_developer_or_designer_can_be_given_every_kind_of_client_work(self):
        for category in ('photo_edit', 'creative', 'video', 'advertisement', 'website', 'campaign', 'other'):
            self.assertIn(self.dev, svc.assignees_for(category), category)

    def test_a_developer_sees_only_what_is_theirs(self):
        mine = self.website()
        other = self.internal(assignee=self.sales)
        seen = set(svc.tasks_for(self.dev).values_list('pk', flat=True))
        self.assertEqual(seen, {mine.pk})
        self.assertNotIn(other.pk, seen)

    def test_the_assigned_person_has_it_and_is_told_before_anyone_approves(self):
        task = self.website()
        self.assertEqual((task.status, task.assignee_id, task.needs_approval), ('assigned', self.dev.pk, True))
        self.assertTrue(Notification.objects.filter(user=self.dev, event_type='work_assigned').exists())

    def test_an_internal_task_can_go_to_anyone_on_the_team(self):
        task = self.internal(assignee=self.u['manager'])
        self.assertEqual(task.assignee_id, self.u['manager'].pk)

    def test_a_person_who_cannot_work_tasks_cannot_be_assigned_and_nothing_is_created(self):
        with self.assertRaises(svc.WorkError):
            self.internal(assignee=self.u['finance'])
        self.assertFalse(Requirement.objects.exists())
        self.assertFalse(WorkTask.objects.exists())

    def test_assigning_from_the_form(self):
        from crm.models import BriefField
        BriefField.objects.filter(category='website').update(required=False)
        r = self.web(self.sales).post(reverse('crm:studio_new_form', args=['website']), {
            'client': str(self.client_obj.pk), 'source': 'call', 'title': 'New banner', 'description': 'Put the new offer banner on the home page',
            'priority': 'high', 'assignee': str(self.dev.pk)})
        self.assertEqual(r.status_code, 302, r.content[:600])
        task = WorkTask.objects.get(title='New banner')
        self.assertEqual((task.status, task.assignee_id, task.client_id, task.needs_approval), ('assigned', self.dev.pk, self.client_obj.pk, True))

    def test_a_name_that_is_not_on_the_list_is_refused(self):
        r = self.web(self.sales).post(reverse('crm:studio_new_form', args=['other']), {
            'client': 'none', 'title': 'Wrong person', 'description': 'This should not be created at all', 'assignee': str(self.u['finance'].pk)})
        self.assertContains(r, 'Choose who to assign this to from the list')
        self.assertFalse(WorkTask.objects.exists())


class SupervisorApprovalTests(TaskCentreBase):
    def test_the_sales_person_cannot_send_it_to_the_client_themselves(self):
        task = self.website()
        self.to_internal_review(task)
        with self.assertRaisesMessage(svc.WorkError, "needs a supervisor's approval"):
            svc.transition(task, 'client_review', self.sales)
        self.web(self.sales).post(reverse('crm:studio_action', args=[task.pk, 'send_client']))
        self.assertEqual(self.status(task), 'internal_review')

    def test_their_next_step_is_to_send_it_to_the_supervisor(self):
        task = self.website()
        self.to_internal_review(task)
        page = self.web(self.sales).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertContains(page, 'Send to supervisor for approval')
        self.assertNotContains(page, 'Send to client')

    def test_the_supervisor_is_told_and_sees_it_waiting(self):
        task = self.website()
        self.to_supervisor(task)
        self.assertTrue(Notification.objects.filter(user=self.supervisor, event_type='work_supervisor').exists())
        self.assertTrue(Notification.objects.filter(user=self.owner, event_type='work_supervisor').exists())
        home = self.web(self.supervisor).get(reverse('crm:studio_home'))
        self.assertContains(home, 'Waiting for your approval')
        self.assertContains(home, task.number)

    def test_nothing_reaches_the_client_while_it_waits(self):
        task = self.website()
        self.to_supervisor(task)
        self.assertFalse(Notification.objects.filter(user=self.client_user, event_type='work_ready').exists())
        self.assertFalse(task.versions.filter(kind='edit', client_visible=True).exists())

    def test_approving_sends_it_to_the_client(self):
        task = self.website()
        self.to_supervisor(task)
        r = self.web(self.supervisor).post(reverse('crm:studio_action', args=[task.pk, 'send_client']))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.status(task), 'client_review')
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_ready').exists())

    def test_only_a_supervisor_can_approve(self):
        task = self.website()
        self.to_supervisor(task)
        for user in (self.sales, self.u['manager']):
            with self.assertRaises((svc.WorkError, PermissionDenied)):
                svc.transition(task, 'client_review', user)
        self.assertEqual(self.status(task), 'supervisor_review')

    def test_sending_back_needs_a_reason_and_tells_the_people_on_it(self):
        task = self.website()
        self.to_supervisor(task)
        with self.assertRaises(svc.WorkError):
            svc.transition(task, 'changes_internal', self.supervisor)
        svc.transition(task, 'changes_internal', self.supervisor, reason='The logo is stretched')
        told = set(Notification.objects.filter(event_type='work_changes').values_list('user_id', flat=True))
        self.assertLessEqual({self.dev.pk, self.sales.pk}, told)

    def test_the_new_version_goes_through_the_supervisor_again(self):
        task = self.website()
        self.to_supervisor(task)
        svc.transition(task, 'changes_internal', self.supervisor, reason='The logo is stretched')
        svc.transition(task, 'editing', self.dev)
        svc.upload_version(task, self.dev, photo('home2.jpg', color=(1, 2, 3)), send_for_review=True)
        if release.items_for('website').exists():
            release.record_qa(task, self.sales, {i.pk: (True, '') for i in release.items_for('website')})
        with self.assertRaisesMessage(svc.WorkError, "needs a supervisor's approval"):
            svc.transition(task, 'client_review', self.sales)

    def test_a_client_revision_also_comes_back_through_the_supervisor(self):
        task = self.website()
        self.to_supervisor(task)
        svc.transition(task, 'client_review', self.supervisor)
        svc.request_revision(task, self.client_user, 'Make the offer bigger')
        svc.transition(task, 'revision_in_progress', self.dev)
        svc.upload_version(task, self.dev, photo('home3.jpg', color=(9, 9, 9)), send_for_review=True)
        if release.items_for('website').exists():
            release.record_qa(task, self.sales, {i.pk: (True, '') for i in release.items_for('website')})
        with self.assertRaisesMessage(svc.WorkError, "needs a supervisor's approval"):
            svc.transition(task, 'client_review', self.sales)

    def test_a_supervisor_cannot_approve_their_own_work(self):
        task = self.internal(assignee=self.supervisor)
        svc.transition(task, 'editing', self.supervisor)
        svc.transition(task, 'internal_review', self.supervisor, note='Ordered the cards')
        svc.transition(task, 'supervisor_review', self.sales)
        with self.assertRaisesMessage(svc.WorkError, 'someone else has to approve it'):
            svc.transition(task, 'approved', self.supervisor)
        svc.transition(task, 'approved', self.owner)
        self.assertEqual(self.status(task), 'approved')

    def test_an_administrator_can_approve_straight_from_internal_review(self):
        task = self.website()
        self.to_internal_review(task)
        svc.transition(task, 'client_review', self.owner)
        self.assertEqual(self.status(task), 'client_review')

    def test_only_a_supervisor_can_switch_the_approval_off(self):
        task = self.website()
        with self.assertRaises(PermissionDenied):
            svc.set_needs_approval(task, self.sales, False)
        svc.set_needs_approval(task, self.supervisor, False)
        self.to_internal_review(task)
        svc.transition(task, 'client_review', self.sales)
        self.assertEqual(self.status(task), 'client_review')

    def test_it_cannot_be_switched_off_while_it_is_waiting(self):
        task = self.website()
        self.to_supervisor(task)
        with self.assertRaisesMessage(svc.WorkError, 'Approve it or send it back first'):
            svc.set_needs_approval(task, self.supervisor, False)

    def test_a_sales_person_cannot_skip_it_from_the_form(self):
        self.web(self.sales).post(reverse('crm:studio_new_form', args=['other']), {
            'client': 'none', 'title': 'No tick', 'description': 'Posted without the approval box ticked'})
        self.assertTrue(WorkTask.objects.get(title='No tick').needs_approval)

    def test_a_supervisor_can_create_without_it(self):
        self.web(self.supervisor).post(reverse('crm:studio_new_form', args=['other']), {
            'client': 'none', 'title': 'Small thing', 'description': 'A small job that needs no second look'})
        self.assertFalse(WorkTask.objects.get(title='Small thing').needs_approval)
        self.web(self.supervisor).post(reverse('crm:studio_new_form', args=['other']), {
            'client': 'none', 'title': 'Big thing', 'description': 'A big job that does need a second look', 'needs_approval': '1'})
        self.assertTrue(WorkTask.objects.get(title='Big thing').needs_approval)

    def test_photos_keep_their_usual_flow(self):
        task = self.tasks(self.submit(n=1))[0]
        self.assertFalse(task.needs_approval)
        task = self.to_client(task)
        self.assertEqual(task.status, 'client_review')


class InternalTaskTests(TaskCentreBase):
    def test_the_whole_life_of_an_internal_task(self):
        task = self.internal(preferred_deadline=india.today() + timedelta(days=3))
        self.assertEqual((task.client_id, task.deadline, task.noun), (None, india.today() + timedelta(days=3), 'task'))
        svc.transition(task, 'editing', self.dev)
        svc.transition(task, 'internal_review', self.dev, note='Ordered from the printer, they come on Friday')
        svc.transition(task, 'supervisor_review', self.sales)
        svc.transition(task, 'approved', self.supervisor)
        task.refresh_from_db()
        self.assertEqual((task.status, task.status_label), ('approved', 'Completed'))
        self.assertTrue(Notification.objects.filter(user=self.dev, title=f'{task.number} is completed').exists())

    def test_it_can_be_finished_with_words_instead_of_a_file_but_not_with_nothing(self):
        task = self.internal()
        svc.transition(task, 'editing', self.dev)
        with self.assertRaisesMessage(svc.WorkError, 'Write what was done'):
            svc.transition(task, 'internal_review', self.dev)
        r = self.web(self.dev).post(reverse('crm:studio_action', args=[task.pk, 'finish']), {'note': 'All two hundred are printed'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.status(task), 'internal_review')

    def test_without_approval_the_person_who_created_it_completes_it(self):
        task = self.internal(needs_approval=False)
        svc.transition(task, 'editing', self.dev)
        svc.transition(task, 'internal_review', self.dev, note='Done and checked')
        self.web(self.sales).post(reverse('crm:studio_action', args=[task.pk, 'complete']))
        self.assertEqual(self.status(task), 'approved')

    def test_a_completed_task_can_be_sent_back(self):
        task = self.internal(needs_approval=False)
        svc.transition(task, 'editing', self.dev)
        svc.transition(task, 'internal_review', self.dev, note='Done and checked')
        svc.transition(task, 'approved', self.sales)
        svc.transition(task, 'changes_internal', self.sales, reason='The phone number is old')
        self.assertEqual(self.status(task), 'changes_internal')

    def test_it_never_goes_to_a_client(self):
        task = self.internal()
        svc.transition(task, 'editing', self.dev)
        svc.transition(task, 'internal_review', self.dev, note='Done and checked')
        for to in ('client_review', 'clarification'):
            with self.assertRaises(svc.WorkError):
                svc.transition(task, to, self.owner, reason='Trying anyway')
            with self.assertRaisesMessage(svc.WorkError, 'does not go to a client'):
                svc.intervene(task, to, self.owner, reason='Trying anyway')

    def test_files_and_voice_notes_work_without_a_client(self):
        task = self.internal(photos=[photo('sample.jpg')])
        self.assertTrue(task.versions.get().storage_key.startswith('client-internal/'))
        svc.comment(task, self.sales, '', voice=(b'x' * 64, 'audio/webm', 'webm', 4))
        self.assertTrue(task.voices.get().storage_key.startswith('client-internal/voice/'))

    def test_a_comment_marked_for_the_client_stays_internal(self):
        task = self.internal()
        ev = svc.comment(task, self.sales, 'Use the new logo', visibility='client')
        self.assertEqual(ev.visibility, 'internal')

    def test_no_client_login_can_see_it(self):
        task = self.internal()
        self.assertFalse(svc.tasks_for(self.client_user).filter(pk=task.pk).exists())
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_detail', args=[task.pk])).status_code, 404)

    def test_every_page_it_appears_on_opens(self):
        task = self.internal()
        web = self.web(self.owner)
        for name, args, query in (('studio_home', [], ''), ('studio_list', [], ''), ('studio_list', [], '?quick=internal'), ('studio_list', [], '?export=csv'),
                                  ('studio_detail', [task.pk], ''), ('studio_requirements', [], ''), ('studio_requirement', [task.requirement_id], ''),
                                  ('studio_team', [], ''), ('dashboard_studio', [], '')):
            r = web.get(reverse(f'crm:{name}', args=args) + query)
            self.assertEqual(r.status_code, 200, f'{name}{query}')
        self.assertContains(web.get(reverse('crm:studio_detail', args=[task.pk])), 'Internal task')

    def test_reminders_escalations_and_the_health_check_cope_with_it(self):
        late = self.internal()
        WorkTask.objects.filter(pk=late.pk).update(deadline=india.today() - timedelta(days=9))
        waiting = svc.create_requirement(client=None, actor=self.sales, category='other', title='Nobody has this', description='Nobody has picked this one up yet').tasks.get()
        WorkTask.objects.filter(pk=waiting.pk).update(created_at=timezone.now() - timedelta(days=4))
        jobs.reminders()
        monthly.escalate()
        self.assertTrue(Notification.objects.filter(event_type='work_overdue', title=f'{late.number} is late').exists())
        self.assertTrue(integrity.check_work_flow())


class MeetingTests(TaskCentreBase):
    def test_a_meeting_needs_a_date_and_time(self):
        with self.assertRaisesMessage(svc.WorkError, 'date and time of the meeting'):
            svc.create_requirement(client=None, actor=self.sales, category='meeting', title='Catch up')

    def test_it_cannot_be_put_in_the_past(self):
        with self.assertRaisesMessage(svc.WorkError, 'today or later'):
            self.meeting(when=timezone.now() - timedelta(days=3))

    def test_creating_one_from_the_form(self):
        when = timezone.localtime(timezone.now() + timedelta(days=3)).replace(hour=16, minute=30, second=0, microsecond=0)
        r = self.web(self.sales).post(reverse('crm:studio_new_form', args=['meeting']), {
            'client': 'none', 'title': 'Monday plan', 'meeting_at': when.strftime('%Y-%m-%dT%H:%M'), 'meeting_place': 'Google Meet',
            'assignee': str(self.u['manager'].pk), 'priority': 'normal'})
        self.assertEqual(r.status_code, 302, r.content[:600])
        task = WorkTask.objects.get(title='Monday plan')
        self.assertEqual((task.category, task.meeting_at, task.meeting_place, task.deadline, task.assignee_id),
                         ('meeting', when, 'Google Meet', when.date(), self.u['manager'].pk))

    def test_it_is_written_up_and_approved_without_any_file_or_quality_check(self):
        task = self.meeting(assignee=self.dev)
        self.assertFalse(release.qa_state(task)['required'])
        with self.assertRaisesMessage(svc.WorkError, 'Write what happened in the meeting'):
            svc.transition(task, 'internal_review', self.dev)
        svc.transition(task, 'internal_review', self.dev, note='They want the gold plan from January')
        svc.transition(task, 'supervisor_review', self.sales)
        svc.transition(task, 'approved', self.supervisor)
        self.assertEqual(self.status(task), 'approved')

    def test_the_page_offers_the_meeting_is_done(self):
        task = self.meeting(assignee=self.dev)
        page = self.web(self.dev).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertContains(page, 'The meeting is done')
        self.assertContains(page, 'Office, Kochi')
        self.assertNotContains(page, 'Start work')

    def test_it_can_be_moved_to_another_day(self):
        task = self.meeting(assignee=self.dev)
        when = timezone.localtime(timezone.now() + timedelta(days=6)).replace(hour=11, minute=0, second=0, microsecond=0)
        r = self.web(self.sales).post(reverse('crm:studio_action', args=[task.pk, 'meeting']),
                                      {'meeting_at': when.strftime('%Y-%m-%dT%H:%M'), 'meeting_place': 'Client office'})
        self.assertEqual(r.status_code, 302)
        task.refresh_from_db()
        self.assertEqual((task.meeting_at, task.meeting_place, task.deadline), (when, 'Client office', when.date()))
        self.assertTrue(Notification.objects.filter(user=self.dev, title=f'The meeting {task.number} has changed').exists())

    def test_a_meeting_with_a_client_is_never_shown_to_that_client(self):
        task = self.meeting(client=self.client_obj, assignee=self.sales, coordinator_note='They are unhappy with the price')
        c = self.web(self.client_user)
        self.assertFalse(svc.tasks_for(self.client_user).filter(pk=task.pk).exists())
        self.assertFalse(svc.requirements_for(self.client_user).filter(pk=task.requirement_id).exists())
        self.assertEqual(c.get(reverse('crm:studio_detail', args=[task.pk])).status_code, 404)
        self.assertNotContains(c.get(reverse('crm:studio_list')), 'Show the new catalogue')
        self.assertFalse(svc.is_client_of(self.client_user, task))
        svc.set_instructions(task, self.sales, 'Bring the price list')
        svc.comment(task, self.sales, 'They may bring a partner', visibility='client')
        svc.transition(task, 'internal_review', self.sales, note='Went well')
        svc.transition(task, 'supervisor_review', self.sales)
        svc.transition(task, 'approved', self.owner)
        self.assertFalse(Notification.objects.filter(user=self.client_user).exists())
        self.assertFalse(task.events.filter(visibility='client', kind__in=('comment', 'status', 'submitted')).exists())

    def test_it_is_left_out_of_the_clients_monthly_summary(self):
        self.meeting(client=self.client_obj)
        self.assertIsNone(monthly.studio_month(self.client_obj, india.today()))


class CopyMessageTests(TaskCentreBase):
    def test_the_message_has_what_someone_needs(self):
        task = self.website(priority='high')
        svc.set_deadline(task, self.sales, india.today() + timedelta(days=4))
        task.refresh_from_db()
        text = svc.share_message(task, 'https://example.test/crm/studio/1/')
        for part in (f'*{task.number}: Festival theme for the home page*', 'Type: Website', 'Client: Acme', 'Assigned to: Dev',
                     f'Due: {task.deadline:%d %b}', 'Priority: High', 'Status: Assigned', 'Christmas theme', 'Open: https://example.test/crm/studio/1/'):
            self.assertIn(part, text, part)

    def test_team_notes_and_comments_are_not_in_it(self):
        task = self.website(coordinator_note='This client pays late')
        svc.comment(task, self.sales, 'Do not promise a date')
        text = svc.share_message(task, 'https://example.test/')
        self.assertNotIn('pays late', text)
        self.assertNotIn('promise a date', text)

    def test_a_meeting_says_when_and_where(self):
        text = svc.share_message(self.meeting(), 'https://example.test/')
        self.assertIn('Internal task', text)
        self.assertIn('When: ', text)
        self.assertIn('Where: Office, Kochi', text)

    def test_the_team_get_the_buttons(self):
        task = self.website()
        for user in (self.sales, self.dev, self.supervisor):
            page = self.web(user).get(reverse('crm:studio_detail', args=[task.pk]))
            self.assertContains(page, 'Copy message', msg_prefix=str(user))
            self.assertContains(page, 'https://wa.me/?text=', msg_prefix=str(user))

    def test_the_client_does_not(self):
        task = self.website()
        page = self.web(self.client_user).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Copy message')


class RoleMigrationTests(TaskCentreBase):
    def setUp(self):
        super().setUp()
        self.migration = import_module('crm.migrations.0034_task_centre')

    def test_existing_roles_get_the_new_access(self):
        for code in ('team_member', 'project_manager'):
            role = Role.objects.get(code=code)
            role.grants = {k: v for k, v in role.grants.items() if k != 'studio'}
            role.save()
        Role.objects.filter(code='studio_supervisor').update(name='Studio Supervisor')
        self.migration.give_access(django_apps, None)
        self.assertEqual(Role.objects.get(code='team_member').grants['studio'], {'view': 'own', 'edit': 'own'})
        self.assertEqual(Role.objects.get(code='project_manager').grants['studio']['create'], 'team')
        self.assertEqual(Role.objects.get(code='studio_supervisor').name, 'Supervisor')

    def test_what_an_administrator_already_set_is_left_alone(self):
        role = Role.objects.get(code='team_member')
        role.grants = {**role.grants, 'studio': {'view': 'company'}}
        role.save()
        Role.objects.filter(code='studio_supervisor').update(name='Quality lead')
        self.migration.give_access(django_apps, None)
        self.assertEqual(Role.objects.get(code='team_member').grants['studio'], {'view': 'company'})
        self.assertEqual(Role.objects.get(code='studio_supervisor').name, 'Quality lead')


class DeveloperTaskTests(TaskCentreBase):
    """Development, bug and QA tasks: the same engine, in developers' words, with a day log, links and a calendar."""

    def dev_task(self, category='development', **kw):
        req = svc.create_requirement(client=None, actor=self.sales, category=category, title='Login with a phone number',
                                     description='Let people sign in with an OTP', needs_approval=False, assignee=self.dev,
                                     preferred_deadline=india.today() + timedelta(days=2), **kw)
        return req.tasks.get()

    def test_the_stages_are_named_in_developers_words(self):
        task = self.dev_task()
        page = self.web(self.dev).get(reverse('crm:studio_detail', args=[task.pk])).content.decode()
        self.assertIn('To do', page)
        self.assertIn('Start developing', page)
        svc.transition(task, 'editing', self.dev)
        task.refresh_from_db()
        self.assertEqual(task.status_label, 'Developing')
        self.assertIn('Send for testing', self.web(self.dev).get(reverse('crm:studio_detail', args=[task.pk])).content.decode())
        svc.transition(task, 'internal_review', self.dev, note='Done: https://github.com/example/app/pull/7')
        task.refresh_from_db()
        self.assertEqual(task.status_label, 'Testing')
        self.assertTrue(Notification.objects.filter(user=self.sales, title=f'{task.number} is ready for testing').exists())
        self.assertIn('Needs a fix', self.web(self.sales).get(reverse('crm:studio_detail', args=[task.pk])).content.decode())
        svc.transition(task, 'changes_internal', self.sales, reason='The OTP never arrives')
        task.refresh_from_db()
        self.assertEqual(task.status_label, 'Fix needed')
        self.assertTrue(task.requirement.events.filter(summary__contains='from "Testing" to "Fix needed"').exists())
        self.assertTrue(Notification.objects.filter(user=self.dev, title=f'Fix needed: {task.number}').exists())
        svc.transition(task, 'editing', self.dev)
        svc.transition(task, 'internal_review', self.dev, note='Fixed the sender id')
        svc.transition(task, 'approved', self.sales)
        task.refresh_from_db()
        self.assertEqual(task.status_label, 'Completed')

    def test_qa_and_bug_tasks_have_their_own_words(self):
        qa, bug = self.dev_task('qa'), self.dev_task('bug')
        svc.transition(qa, 'editing', self.dev)
        svc.transition(bug, 'editing', self.dev)
        qa.refresh_from_db(); bug.refresh_from_db()
        self.assertEqual((qa.status_label, bug.status_label), ('Testing', 'Fixing'))
        self.assertIn('Testing done', self.web(self.dev).get(reverse('crm:studio_detail', args=[qa.pk])).content.decode())

    def test_todays_work_is_marked_and_reaches_the_day_log(self):
        from crm.modules.performance import daylog
        task = self.dev_task()
        r = self.web(self.dev).post(reverse('crm:studio_action', args=[task.pk, 'comment']),
                                    {'body': 'Built the OTP screen. Preview: https://preview.example.test/otp', 'daylog': '1'})
        self.assertEqual(r.status_code, 302)
        ev = task.requirement.events.get(kind='daylog')
        page = self.web(self.sales).get(reverse('crm:studio_detail', args=[task.pk])).content.decode()
        self.assertIn('badge badge-blue mt-1">Today\'s work</span>', page)
        self.assertIn('href="https://preview.example.test/otp"', page)          # links in an update can be clicked
        self.assertEqual(ev.actor, self.dev)
        self.assertTrue(any(row['tag'] == "Today's work" for row in daylog.entries(self.dev, india.today())['rows']))

    def test_the_calendar_shows_each_task_on_its_day(self):
        task = self.dev_task()
        undated = svc.create_requirement(client=None, actor=self.sales, category='bug', title='Footer overlaps on small phones',
                                         description='Seen on a 360 px screen', needs_approval=False, assignee=self.dev).tasks.get()
        r = self.web(self.dev).get(reverse('crm:studio_calendar') + '?view=month&group=engineering')
        self.assertEqual(r.status_code, 200)
        body = r.content.decode()
        self.assertIn(f'{task.number} Login with a phone number', body)
        self.assertIn('No date yet', body)
        self.assertIn(f'{undated.number} Footer overlaps', body)
        week = self.web(self.dev).get(reverse('crm:studio_calendar') + f'?view=week&start={india.today().isoformat()}').content.decode()
        self.assertIn(f'{task.number} Login with a phone number', week)
        design_only = self.web(self.dev).get(reverse('crm:studio_calendar') + '?view=month&group=design').content.decode()
        self.assertNotIn(f'{task.number} Login', design_only)
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_calendar')).status_code, 302)
