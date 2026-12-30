"""The task engine as one whole: one waiting room, reopening delivered work, time on tasks, comments pinned on pictures, nothing left
waiting without someone being told, and one place for every task (the old project tasks send people to the Task Centre)."""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils import timezone

from crm.models import Notification, OperationalException, WorkTask, WorkTime
from crm.modules.studio import jobs, monthly
from crm.modules.studio import services as svc

from .test_studio import StudioBase, photo


class WaitingRoomTests(StudioBase):
    def test_a_new_task_is_assigned_straight_from_new_request(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assertEqual(a.status, 'new')
        self.assertNotIn('coordinator_review', svc.moves_from(a))
        self.assertNotIn('ready', svc.moves_from(a))
        self.assign(a)
        a.refresh_from_db()
        self.assertEqual(a.status, 'assigned')

    def test_an_answered_question_goes_back_to_new_request(self):
        a = self.tasks(self.submit(n=1))[0]
        svc.transition(a, 'clarification', self.u['sales'], reason='Which logo?')
        svc.transition(a, 'new', self.u['sales'])
        a.refresh_from_db()
        self.assertEqual(a.status, 'new')

    def test_the_folded_statuses_are_not_offered(self):
        a = self.tasks(self.submit(n=1))[0]
        page = self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[a.pk]))
        self.assertNotContains(page, 'Check the request')
        self.assertNotContains(page, 'value="coordinator_review"')


class ReopenTests(StudioBase):
    def delivered(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        svc.approve(a, self.client_user)
        svc.transition(a, 'delivered', self.u['sales'])
        a.refresh_from_db()
        return a

    def test_approved_work_is_final_for_the_client_and_a_coordinator_reopens_it_with_a_reason(self):
        a = self.delivered()
        page = self.web(self.client_user).get(reverse('crm:studio_detail', args=[a.pk]))
        self.assertNotContains(page, 'Reopen for changes')
        with self.assertRaises(PermissionDenied):
            svc.transition(a, 'revision_requested', self.client_user, reason='Change it again please')
        self.assertContains(self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[a.pk])), 'Reopen for changes')
        with self.assertRaises(svc.WorkError):
            svc.transition(a, 'revision_requested', self.u['sales'], reason='')
        svc.transition(a, 'revision_requested', self.u['sales'], reason='The phone number on the poster is wrong')
        a.refresh_from_db()
        self.assertEqual(a.status, 'revision_requested')
        self.assertEqual(a.revision_count, 1)       # reopening counts as a round of changes
        self.assertTrue(a.approvals.filter(decision='revision').exists())

    def test_the_editor_cannot_reopen_it(self):
        a = self.delivered()
        with self.assertRaises(PermissionDenied):
            svc.transition(a, 'revision_requested', self.editor, reason='I want to fix it')


class TimeTests(StudioBase):
    def started(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        svc.transition(a, 'editing', self.editor)
        a.refresh_from_db()
        return a

    def test_the_timer_runs_while_the_work_is_in_progress(self):
        a = self.started()
        t = WorkTime.objects.get(task=a)
        self.assertTrue(t.running)
        WorkTime.objects.filter(pk=t.pk).update(started_at=timezone.now() - timedelta(minutes=42))
        svc.upload_version(a, self.editor, photo('e.jpg', color=(1, 99, 1)), send_for_review=True)
        t.refresh_from_db()
        self.assertFalse(t.running)
        self.assertEqual(t.minutes, 42)
        self.assertEqual(svc.time_on(a)['total'], 42)

    def test_one_person_has_one_running_timer(self):
        a = self.started()
        b = self.tasks(self.submit(n=1))[0]
        self.assign(b)
        svc.transition(b, 'editing', self.editor)
        self.assertEqual(WorkTime.objects.filter(user=self.editor, ended_at__isnull=True).count(), 1)
        self.assertEqual(WorkTime.objects.get(user=self.editor, ended_at__isnull=True).task_id, b.pk)
        self.assertTrue(WorkTime.objects.filter(task=a, ended_at__isnull=False).exists())

    def test_a_forgotten_timer_counts_a_working_day_at_most(self):
        a = self.started()
        WorkTime.objects.filter(task=a).update(started_at=timezone.now() - timedelta(hours=30))
        self.assertEqual(svc.close_forgotten_timers(), 1)
        self.assertEqual(WorkTime.objects.get(task=a).minutes, svc.MAX_SESSION_MINUTES)

    def test_time_can_be_added_by_hand_with_a_reason_and_paused(self):
        a = self.started()
        svc.timer(a, self.editor, False)
        self.assertFalse(WorkTime.objects.filter(task=a, ended_at__isnull=True).exists())
        with self.assertRaises(svc.WorkError):
            svc.add_time(a, self.editor, 30, '')
        svc.add_time(a, self.editor, 30, 'Font research before starting')
        self.assertGreaterEqual(svc.time_on(a)['total'], 30)
        with self.assertRaises(svc.WorkError):
            svc.timer(a, self.u['sales'], True)          # only the person doing the work runs a timer

    def test_reassigning_stops_the_previous_persons_timer(self):
        a = self.started()
        svc.assign(a, self.editor2, self.u['sales'])
        self.assertFalse(WorkTime.objects.filter(task=a, user=self.editor, ended_at__isnull=True).exists())

    def test_the_time_report_shows_people_and_clients(self):
        a = self.started()
        svc.add_time(a, self.editor, 90, 'Second layout')
        svc.timer(a, self.editor, False)
        page = self.web(self.u['owner']).get(reverse('crm:studio_time'))
        self.assertContains(page, '1h 30m')
        self.assertContains(page, self.client_obj.display_name)
        own = self.web(self.editor).get(reverse('crm:studio_time'))
        self.assertContains(own, 'Your own time')

    def test_the_task_page_shows_the_time(self):
        a = self.started()
        page = self.web(self.editor).get(reverse('crm:studio_detail', args=[a.pk]))
        self.assertContains(page, 'Time spent')
        self.assertContains(page, 'Pause my timer')


class PinTests(StudioBase):
    def in_review(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        return a, a.latest_edit()

    def test_the_client_pins_a_comment_and_the_designer_sees_it(self):
        a, v = self.in_review()
        client = self.web(self.client_user)
        r = client.post(reverse('crm:studio_image_pin', args=[v.pk]), {'x': '0.25', 'y': '0.75', 'body': 'Make the logo bigger'})
        self.assertEqual(r.status_code, 302)
        pin = v.pins.get()
        self.assertEqual((pin.number, pin.x, pin.y, pin.client_visible), (1, 0.25, 0.75, True))
        self.assertTrue(Notification.objects.filter(user=self.editor, event_type='work_pin').exists())
        self.assertContains(self.web(self.editor).get(reverse('crm:studio_image', args=[v.pk])), 'Make the logo bigger')

    def test_a_team_pin_stays_inside_the_team(self):
        a, v = self.in_review()
        svc.add_pin(v, self.u['sales'], 0.5, 0.5, 'Check the kerning here')
        self.assertEqual(list(svc.pins_for(self.client_user, v)), [])
        self.assertNotContains(self.web(self.client_user).get(reverse('crm:studio_image', args=[v.pk])), 'kerning')

    def test_pins_travel_with_the_clients_request_for_changes(self):
        a, v = self.in_review()
        svc.add_pin(v, self.client_user, 0.1, 0.1, 'Phone number is wrong')
        svc.decide_image(v, self.client_user, 'rejected', 'Please fix the details')
        v.refresh_from_db()
        self.assertIn('point 1: Phone number is wrong', v.decision_suggestion)

    def test_the_designer_marks_a_point_done(self):
        a, v = self.in_review()
        pin = svc.add_pin(v, self.client_user, 0.3, 0.3, 'Brighter')
        self.web(self.editor).post(reverse('crm:studio_pin_resolve', args=[pin.pk]))
        pin.refresh_from_db()
        self.assertIsNotNone(pin.resolved_at)

    def test_a_pin_needs_a_spot_and_words(self):
        a, v = self.in_review()
        with self.assertRaises(svc.WorkError):
            svc.add_pin(v, self.client_user, 2, 0.5, 'Off the picture')
        with self.assertRaises(svc.WorkError):
            svc.add_pin(v, self.client_user, 0.5, 0.5, '')


class ChasingTests(StudioBase):
    def test_an_unanswered_question_is_chased_then_escalated(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        q = svc.ask_question(a, self.editor, 'Which colour should the logo be?', audience='client')
        type(q).objects.filter(pk=q.pk).update(created_at=timezone.now() - timedelta(days=4))
        jobs.reminders()
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_question_wait').exists())
        monthly.escalate()
        self.assertTrue(OperationalException.objects.filter(kind='work_question_open', status='open').exists())
        svc.answer_question(q, self.client_user, 'Blue')
        monthly.escalate()
        self.assertFalse(OperationalException.objects.filter(kind='work_question_open', status='open').exists())

    def test_approved_work_without_production_files_is_chased(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        WorkTask.objects.filter(pk=a.pk).update(category='creative')
        svc.approve(a, self.client_user)
        WorkTask.objects.filter(pk=a.pk).update(status_changed_at=timezone.now() - timedelta(days=4))
        jobs.reminders()
        self.assertTrue(Notification.objects.filter(user=self.editor, event_type='work_production_wait').exists())
        monthly.escalate()
        self.assertTrue(OperationalException.objects.filter(kind='work_production', status='open').exists())

    def test_finished_work_nobody_delivered_is_chased(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])        # a photo edit: ready to deliver once approved
        svc.approve(a, self.client_user)
        WorkTask.objects.filter(pk=a.pk).update(status_changed_at=timezone.now() - timedelta(days=4))
        jobs.reminders()
        self.assertTrue(Notification.objects.filter(event_type='work_deliver_wait').exists())
        monthly.escalate()
        self.assertTrue(OperationalException.objects.filter(kind='work_undelivered', status='open').exists())

    def test_the_approval_notice_says_what_comes_next(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        WorkTask.objects.filter(pk=a.pk).update(category='creative')
        svc.approve(a, self.client_user)
        n = Notification.objects.filter(user=self.editor, event_type='work_approved').latest('id')
        self.assertIn('production files', n.body)


class OneEngineTests(StudioBase):
    def test_project_tasks_are_gone_from_the_menu_and_old_links_lead_to_the_task_centre(self):
        from crm.core import nav
        self.assertNotIn('crm:task_list', str(nav.__dict__.get('MOBILE_TABS')))
        staff = self.web(self.u['owner'])
        self.assertRedirects(staff.get('/crm/tasks/'), reverse('crm:studio_mine'), fetch_redirect_response=False)
        self.assertRedirects(staff.get('/crm/timesheet/'), reverse('crm:studio_time'), fetch_redirect_response=False)

    def test_the_connector_creates_and_moves_task_centre_tasks(self):
        from .test_mcp_tools import call
        out = call('create_task', self.u['owner'], title='Year-end poster', client_id=self.client_obj.pk, category='creative',
                   description='A poster for the year-end sale', assignee_username=self.editor.username)
        task = WorkTask.objects.get(pk=out['id'])
        self.assertEqual((task.title, task.assignee_id, task.status), ('Year-end poster', self.editor.pk, 'assigned'))
        listed = call('list_tasks', self.u['owner'], client_id=self.client_obj.pk)
        self.assertIn(task.pk, [r['id'] for r in listed])
        call('set_task_status', self.u['owner'], task_id=task.pk, status='on_hold', reason='Client is travelling')
        task.refresh_from_db()
        self.assertEqual(task.status, 'on_hold')
        logged = call('log_time', self.u['owner'], task_id=task.pk, minutes=20, note='Call with the client')
        self.assertTrue(logged['ok'])
