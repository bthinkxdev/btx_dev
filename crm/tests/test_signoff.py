"""End-of-day sign-off, the operations manager's Team today page and the daily report to the CEO, and the engineering task kinds."""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client as HttpClient
from django.urls import reverse
from django.utils import timezone

from crm.models import (AuditLog, ChecklistTick, CompanySettings, DailyReport, DaySignoff, LeadActivity, Notification, SignoffFile, TeamDayReport,
                        UserProfile, UserSession, WorkPeriod)
from crm.modules.signoff import jobs as signoff_jobs
from crm.modules.signoff import services as svc
from crm.modules.teamday import services as team
from crm.modules.worktime import services as wt

from .base import PASSWORD, CrmTestCase
from .test_task_centre import TaskCentreBase

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 64
NOTE = 'Finished the landing page, the contact form is pending.'


class SignoffCase(CrmTestCase):
    """dev and sales report to manager, who reports to owner. The setting is on."""

    def setUp(self):
        super().setUp()
        CompanySettings.objects.filter(pk=CompanySettings.get().pk).update(signoff_required=True)
        for key in ('dev', 'sales', 'sales_b'):
            UserProfile.objects.filter(user=self.u[key]).update(manager=self.u['manager'])
        UserProfile.objects.filter(user=self.u['manager']).update(manager=self.u['owner'])
        users = get_user_model().objects.in_bulk([u.pk for u in self.u.values()])
        self.u = {k: users[u.pk] for k, u in self.u.items()}           # fresh profiles, with the managers just set
        self.dev, self.manager, self.owner = self.u['dev'], self.u['manager'], self.u['owner']

    def start(self, user, at=None):
        wt.on_login(user, at or timezone.now() - timedelta(minutes=5))

    def web(self, user):
        c = HttpClient()
        c.force_login(user)
        return c

    def ask(self, user=None, note=NOTE, **kw):
        user = user or self.dev
        if not WorkPeriod.objects.filter(user=user, day=wt.local_day()).exists():
            self.start(user)
        return svc.request(user, note=note, **kw)


class RequestTests(SignoffCase):
    def test_a_day_that_has_not_started_has_nothing_to_sign_off(self):
        with self.assertRaises(svc.SignoffError):
            svc.request(self.dev, note=NOTE)
        self.assertTrue(svc.logout_allowed(self.dev)[0])

    def test_the_request_goes_to_the_manager_with_a_frozen_view_of_the_day(self):
        s = self.ask()
        self.assertEqual((s.status, s.reviewer), ('requested', self.manager))
        rnd = s.latest_round()
        self.assertEqual(rnd.seq, 1)
        self.assertIn('task_rows', rnd.review)
        self.assertIn('time', rnd.review)
        self.assertTrue(Notification.objects.filter(user=self.manager, event_type='signoff_requested').exists())
        self.assertTrue(AuditLog.objects.filter(action='signoff.requested').exists())

    def test_a_short_note_is_refused_and_asking_twice_is_refused(self):
        self.start(self.dev)
        with self.assertRaises(svc.SignoffError):
            svc.request(self.dev, note='done')
        self.ask()
        with self.assertRaises(svc.SignoffError):
            self.ask()

    def test_a_returned_day_is_asked_again_and_every_round_is_kept(self):
        s = self.ask()
        with self.assertRaises(svc.SignoffError):
            svc.decide(s, self.manager, approve=False, reason='')
        svc.decide(s, self.manager, approve=False, reason='Attach the test report')
        s.refresh_from_db()
        self.assertEqual(s.status, 'returned')
        self.assertTrue(Notification.objects.filter(user=self.dev, event_type='signoff_returned').exists())
        self.assertFalse(svc.logout_allowed(self.dev)[0])
        s = self.ask(note='Added the test report as asked, all passing.')
        self.assertEqual((s.status, s.rounds.count()), ('requested', 2))
        self.assertEqual(list(s.rounds.order_by('seq').values_list('decision', flat=True)), ['returned', ''])

    def test_approval_ends_the_day_at_the_request_time_and_allows_signing_out(self):
        s = self.ask()
        asked = s.requested_at
        svc.decide(s, self.manager, approve=True)
        s.refresh_from_db()
        self.assertEqual((s.status, s.decided_by), ('approved', self.manager))
        p = WorkPeriod.objects.get(user=self.dev, day=wt.local_day())
        self.assertEqual((p.ended_at, p.end_reason), (asked, 'signoff'))
        self.assertTrue(svc.logout_allowed(self.dev)[0])
        self.assertTrue(Notification.objects.filter(user=self.dev, event_type='signoff_approved').exists())
        with self.assertRaises(svc.SignoffError):
            svc.decide(s, self.manager, approve=False, reason='Too late now')

    def test_signing_out_is_blocked_until_the_day_is_signed_off(self):
        self.start(self.dev)
        c = self.web(self.dev)
        r = c.post(reverse('crm:logout'))
        self.assertRedirects(r, reverse('crm:my_signoff'), fetch_redirect_response=False)
        self.assertEqual(c.get(reverse('crm:my_signoff')).status_code, 200)

    def test_with_the_setting_off_anyone_can_sign_out(self):
        CompanySettings.objects.filter(pk=CompanySettings.get().pk).update(signoff_required=False)
        self.start(self.dev)
        self.assertTrue(svc.logout_allowed(self.dev)[0])

    def test_administrators_are_not_asked(self):
        self.assertFalse(svc.applies_to(self.owner))
        self.assertTrue(svc.logout_allowed(self.owner)[0])

    def test_files_go_with_the_request_and_only_the_people_involved_can_open_them(self):
        s = self.ask(files=[SimpleUploadedFile('report.png', PNG, content_type='image/png')])
        f = SignoffFile.objects.get(round__signoff=s)
        url = reverse('crm:signoff_file', args=[f.pk])
        self.assertEqual(self.web(self.manager).get(url).status_code, 200)
        self.assertEqual(self.web(self.dev).get(url).status_code, 200)
        self.assertEqual(self.web(self.u['sales_b']).get(url).status_code, 404)
        with self.assertRaises(svc.SignoffError):
            self.ask(user=self.u['sales'], files=[SimpleUploadedFile('x.exe', b'MZ' + b'0' * 40)])


class ReviewerTests(SignoffCase):
    def test_nobody_reviews_their_own_day_or_a_colleague_s(self):
        s = self.ask()
        for key in ('dev', 'sales_b'):
            with self.assertRaises(Exception):
                svc.decide(s, self.u[key], approve=True)
        self.assertEqual(self.web(self.u['sales_b']).get(reverse('crm:signoff_detail', args=[s.pk])).status_code, 404)
        self.assertEqual(self.web(self.manager).get(reverse('crm:signoff_detail', args=[s.pk])).status_code, 200)

    def test_every_request_also_goes_to_the_administrators_and_either_side_can_decide(self):
        s = self.ask()
        for who in (self.manager, self.owner):
            self.assertTrue(Notification.objects.filter(user=who, event_type='signoff_requested').exists())
            self.assertIn(s, svc.waiting_for(who))
        self.assertIn(svc._name(self.owner), svc.logout_allowed(self.dev)[1])
        svc.decide(s, self.owner, approve=False, reason='Add the screenshots of the form')
        self.assertTrue(Notification.objects.filter(user=self.manager, event_type='signoff_decided').exists())
        self.assertFalse(Notification.objects.filter(user=self.owner, event_type='signoff_decided').exists())
        s = self.ask()
        svc.decide(s, self.manager, approve=True)
        self.assertEqual(DaySignoff.objects.get(pk=s.pk).status, 'approved')
        self.assertEqual(svc.waiting_for(self.owner), [])

    def test_when_the_manager_is_away_the_request_goes_up_to_their_manager(self):
        UserProfile.objects.filter(user=self.manager).update(is_available=False)
        self.assertEqual(self.ask().reviewer, self.owner)

    def test_when_the_manager_is_on_leave_the_request_goes_up_to_their_manager(self):
        real = svc._on_leave
        with mock.patch.object(svc, '_on_leave', lambda u, d: u.pk == self.manager.pk or real(u, d)):
            self.assertEqual(self.ask().reviewer, self.owner)

    def test_the_queue_lists_waiting_requests_for_the_reviewer(self):
        self.ask()
        r = self.web(self.manager).get(reverse('crm:signoff_queue'))
        self.assertContains(r, 'Review')
        self.assertContains(self.web(self.u['sales_b']).get(reverse('crm:signoff_queue')), 'Nobody reports to you')

    def test_a_waiting_request_shows_wherever_the_reviewer_looks_for_approvals(self):
        s = self.ask()
        link = reverse('crm:signoff_detail', args=[s.pk])
        web = self.web(self.manager)
        for name in ('crm:approval_list', 'crm:my_inbox', 'crm:my_day'):
            with self.subTest(page=name):
                page = web.get(reverse(name)).content.decode()
                self.assertIn(link, page)
                self.assertIn('asks to sign off', page)
        self.assertNotIn(link, self.web(self.u['sales']).get(reverse('crm:approval_list')).content.decode())
        svc.decide(s, self.manager, approve=True)
        self.assertNotIn(link, web.get(reverse('crm:approval_list')).content.decode())

    def test_the_page_decision_approves(self):
        s = self.ask()
        r = self.web(self.manager).post(reverse('crm:signoff_decide', args=[s.pk]), {'decision': 'approve'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(DaySignoff.objects.get(pk=s.pk).status, 'approved')

    def test_a_request_left_waiting_goes_to_the_reviewer_s_manager_once(self):
        s = self.ask()
        later = s.requested_at + timedelta(minutes=31)
        self.assertEqual(svc.escalate(now=s.requested_at + timedelta(minutes=10)), 0)
        self.assertEqual(svc.escalate(now=later), 1)
        self.assertEqual(svc.escalate(now=later + timedelta(minutes=30)), 0)
        self.assertTrue(Notification.objects.filter(user=self.owner, event_type='signoff_escalated').exists())

    def test_a_worked_day_never_signed_off_is_recorded_as_missed(self):
        yesterday = wt.local_day() - timedelta(days=1)
        start = timezone.now() - timedelta(days=1)
        WorkPeriod.objects.create(user=self.dev, day=yesterday, started_at=start, ended_at=start + timedelta(hours=8), last_activity_at=start)
        signoff_jobs.nightly()
        self.assertEqual(DaySignoff.objects.get(user=self.dev, day=yesterday).status, 'missed')
        self.assertEqual(svc.record_missed(yesterday), 0)
        self.assertTrue(Notification.objects.filter(user=self.manager, event_type='signoff_missed').exists())


class SalesReviewTests(SignoffCase):
    def test_a_salesperson_s_review_has_calls_follow_ups_and_targets(self):
        from crm.models import Lead, LeadSource
        lead = Lead.objects.create(name='Ravi', phone='+919800000222', source=LeadSource.objects.first(), owner=self.u['sales'],
                                   stage='contacted', created_by=self.u['sales'], next_follow_up_at=timezone.now() + timedelta(days=1))
        LeadActivity.objects.create(lead=lead, kind='call', outcome='connected', summary='Spoke', actor=self.u['sales'], occurred_at=timezone.now())
        r = self.ask(user=self.u['sales']).latest_round().review
        self.assertTrue(r['sales'])
        self.assertIn('followups', r)
        self.assertIn('targets', r)
        self.assertEqual(r['sales_data']['calls'], 1)
        self.assertEqual(r['calls_by_outcome'][0]['n'], 1)


class TeamTodayTests(SignoffCase):
    def test_the_manager_sees_the_checklist_with_figures_and_people(self):
        self.ask()
        r = self.web(self.owner).get(reverse('crm:team_today'))
        self.assertContains(r, 'Morning preparation')
        self.assertContains(r, 'Final management closure')
        self.assertContains(r, 'Waiting for your sign-off')
        self.assertContains(r, 'Dev')

    def test_people_without_the_team_view_cannot_open_it(self):
        self.assertEqual(self.web(self.dev).get(reverse('crm:team_today')).status_code, 403)

    def test_ticking_is_recorded_with_the_time_and_can_be_undone(self):
        c = self.web(self.owner)
        r = c.post(reverse('crm:team_tick'), {'item': 'a1', 'on': '1'})
        self.assertTrue(r.json()['at'])
        c.post(reverse('crm:team_tick'), {'item': 'a1', 'on': '1'})
        self.assertEqual(ChecklistTick.objects.filter(user=self.owner, item='a1').count(), 1)
        c.post(reverse('crm:team_tick'), {'item': 'a1', 'on': '0'})
        self.assertFalse(ChecklistTick.objects.exists())
        self.assertEqual(c.post(reverse('crm:team_tick'), {'item': 'zz'}).status_code, 400)
        yesterday = (wt.local_day() - timedelta(days=1)).isoformat()
        self.assertEqual(c.post(reverse('crm:team_tick'), {'item': 'a1', 'on': '1', 'day': yesterday}).status_code, 400)

    def test_every_figure_on_the_checklist_can_be_computed(self):
        from crm.modules.teamday.figures import Figures
        users = team.people()
        figs = Figures(wt.local_day(), users, team.departments(users)).all()
        self.assertTrue(figs)
        self.assertTrue(all(v is not None for v in figs.values()), [k for k, v in figs.items() if v is None])


class DailyReportTests(SignoffCase):
    def setUp(self):
        super().setUp()
        self.ceo = get_user_model().objects.create_superuser('ceo', 'ceo@example.test', PASSWORD, first_name='Achu')
        UserProfile.objects.filter(user=self.owner).update(manager=self.ceo)
        self.owner = get_user_model().objects.get(pk=self.owner.pk)

    def test_the_report_is_saved_then_sent_to_the_author_s_manager_once(self):
        c = self.web(self.owner)
        url = reverse('crm:team_report')
        c.post(url, {'action': 'save', 'issues': 'Printer broken', 'decisions': '', 'priorities': 'Finish the Acme site'})
        r = TeamDayReport.objects.get(day=wt.local_day())
        self.assertFalse(r.is_sent)
        self.assertEqual(r.issues, 'Printer broken')
        with self.captureOnCommitCallbacks(execute=True):
            c.post(url, {'action': 'send', 'issues': 'Printer broken', 'decisions': 'Approve the new hire', 'priorities': 'Finish the Acme site'})
        r.refresh_from_db()
        self.assertTrue(r.is_sent)
        self.assertEqual(r.sent_to, ['Achu'])
        self.assertIn('departments', r.summary)
        self.assertTrue(Notification.objects.filter(user=self.ceo, event_type='team_report').exists())
        self.assertTrue(any('Approve the new hire' in m.body for m in mail.outbox))
        with self.assertRaises(team.ReportError):
            team.send(wt.local_day(), self.owner, issues='', decisions='', priorities='')
        self.assertContains(c.get(url), 'sent to Achu')


class EngineeringTaskTests(TaskCentreBase):
    def qa(self):
        from crm.modules.studio import services as studio
        return studio.create_requirement(client=None, actor=self.sales, category='qa', title='Test the checkout', description='Run the checkout test plan',
                                         needs_approval=False, assignee=self.dev).tasks.get()

    def test_a_qa_task_records_test_runs_and_a_failure_needs_a_note(self):
        from crm.modules.studio import services as studio
        task = self.qa()
        with self.assertRaises(studio.WorkError):
            studio.record_test_result(task, self.dev, 'failed')
        studio.record_test_result(task, self.dev, 'failed', 'Payment page shows an error')
        task.refresh_from_db()
        self.assertEqual(task.test_result, 'failed')
        studio.record_test_result(task, self.dev, 'passed')
        task.refresh_from_db()
        self.assertEqual(task.test_result, 'passed')
        self.assertEqual(task.requirement.events.filter(kind='test_result').count(), 2)

    def test_only_a_qa_task_has_a_test_result(self):
        from crm.modules.studio import services as studio
        task = self.internal(needs_approval=False)
        with self.assertRaises(studio.WorkError):
            studio.record_test_result(task, self.dev, 'passed')

    def test_development_and_bug_tasks_need_no_production_files_and_are_not_client_kinds(self):
        from crm.models.work import CLIENT_CATEGORIES
        from crm.modules.studio import services as studio
        for kind in ('development', 'bug', 'qa'):
            self.assertIn(kind, studio.NO_PRODUCTION)
            self.assertNotIn(kind, dict(CLIENT_CATEGORIES))

    def test_the_task_page_offers_recording_a_test(self):
        task = self.qa()
        c = self.web(self.dev)
        self.assertContains(c.get(reverse('crm:studio_detail', args=[task.pk])), 'Record test result')
        r = c.post(reverse('crm:studio_action', args=[task.pk, 'test']), {'result': 'blocked', 'note': 'The test server is down'})
        self.assertEqual(r.status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.test_result, 'blocked')


class ReportAfterApprovalTests(SignoffCase):
    """Approval signs the person out on every device; the next page they open is the sign-in page with the day's report, which they
    can close, open again and copy. Every report stays under My daily reports."""

    def sign_in(self, user):
        c = HttpClient()                                                       # through the sign-in page, so the device is on record
        c.post(reverse('crm:login'), {'username': user.username, 'password': PASSWORD})
        return c

    def waiting(self):
        c = self.sign_in(self.dev)
        self.ask()
        return c

    def test_the_next_page_after_approval_opens_the_report_on_the_sign_in_page(self):
        c = self.waiting()
        self.assertEqual(c.get(reverse('crm:my_signoff_status'), HTTP_X_REQUESTED_WITH='XMLHttpRequest').json(), {'status': 'requested'})
        svc.decide(svc.today_for(self.dev), self.manager, approve=True)
        r = c.get(reverse('crm:my_day'))
        self.assertEqual(r.status_code, 302)
        self.assertIn('/crm/login/?report=', r['Location'])
        page = c.get(r['Location'])
        report = DailyReport.objects.filter(user=self.dev, day=wt.local_day()).latest('seq')
        self.assertContains(page, 'Your daily report')
        self.assertContains(page, report.code)
        self.assertContains(page, 'View my daily report')                      # closing it leaves a way back to it
        self.assertContains(page, 'Your day is signed off')
        self.assertFalse(c.get(reverse('crm:my_day')).wsgi_request.user.is_authenticated)   # really signed out

    def test_background_requests_do_not_use_up_the_report_page(self):
        c = self.waiting()
        svc.decide(svc.today_for(self.dev), self.manager, approve=True)
        r = c.get(reverse('crm:my_signoff_status'), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 401)                                   # the waiting page sees it and reloads
        r = c.get(reverse('crm:my_day'), HTTP_SEC_FETCH_MODE='cors')
        self.assertEqual(r.status_code, 401)
        self.assertIn('?report=', c.get(reverse('crm:my_day'), HTTP_SEC_FETCH_MODE='navigate')['Location'])

    def test_every_device_is_signed_out(self):
        phone, laptop = self.waiting(), self.sign_in(self.dev)
        svc.decide(svc.today_for(self.dev), self.manager, approve=True)
        for c in (phone, laptop):
            self.assertIn('/crm/login/?report=', c.get(reverse('crm:my_day'))['Location'])
        self.assertFalse(UserSession.objects.filter(user=self.dev, ended_at__isnull=True).exists())

    def test_a_returned_request_keeps_them_signed_in(self):
        c = self.waiting()
        svc.decide(svc.today_for(self.dev), self.manager, approve=False, reason='Add the test report please')
        self.assertEqual(c.get(reverse('crm:my_signoff_status'), HTTP_X_REQUESTED_WITH='XMLHttpRequest').json(), {'status': 'returned'})
        self.assertEqual(c.get(reverse('crm:my_day')).status_code, 200)

    def test_my_daily_reports_lists_only_my_own_and_copying_is_recorded(self):
        c = self.waiting()
        svc.decide(svc.today_for(self.dev), self.manager, approve=True)
        c.get(reverse('crm:my_day'))                                           # signed out, report shown
        c = self.web(self.dev)                                                 # the next morning, signed in again
        mine = DailyReport.objects.filter(user=self.dev).latest('seq')
        page = c.get(reverse('crm:my_reports'))
        self.assertContains(page, mine.code)
        self.assertContains(page, 'Copy report')
        self.assertContains(c.get(reverse('crm:my_day')), reverse('crm:my_reports'))   # in the name menu
        self.assertNotContains(self.web(self.manager).get(reverse('crm:my_reports')), mine.code)
        c.post(reverse('crm:report_event'), {'token': page.context['reports'][0]['token'], 'event': 'copied'})
        mine.refresh_from_db()
        self.assertEqual(mine.copy_count, 1)
