"""Attendance rules: late login, hours worked, days not logged in, fines in payroll, leave that cuts pay, waivers."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from crm.core import approvals, india
from crm.models import (Attendance, AttendanceNotice, AuditLog, CompanySettings, DayFine, LeaveType, Notification, PayrollRun, WorkPeriod)
from crm.models.worktime import BreakPeriod
from crm.modules.hr import rules
from crm.modules.hr import services as hs
from crm.modules.payroll import runs

from .test_hr import HRBase

FINE = Decimal('500')


def at(day, h, m=0):
    return timezone.make_aware(datetime.combine(day, time(h, m)))


class RulesCase(HRBase):
    """A past month, a salesperson who must log in by 11:00 (on time to 11:15) and leave at 20:00, fine 500 a time."""

    def setUp(self):
        super().setUp()
        self.month = india.add_months(india.month_start(india.today()), -1)
        self.days = india.working_days_list(self.month, india.month_end(self.month))
        CompanySettings.objects.filter(pk=CompanySettings.get().pk).update(attendance_rules_from=self.month)
        self.mgr = self.emp('manager', 'E001')
        self.e = self.emp('sales', 'E002', manager=self.mgr)
        Employee = type(self.e)
        Employee.objects.filter(pk=self.e.pk).update(login_time=time(11, 0), logout_time=time(20, 0), fine_amount=FINE)
        self.e.refresh_from_db()

    def work(self, day, start=(11, 0), end=(20, 0), brk=60):
        """A day of work with one break in the middle."""
        p = WorkPeriod.objects.create(user=self.u['sales'], day=day, started_at=at(day, *start), ended_at=at(day, *end),
                                      last_activity_at=at(day, *end), end_reason='logout')
        if brk:
            b0 = at(day, 14, 0)
            BreakPeriod.objects.create(period=p, started_at=b0, ended_at=b0 + timedelta(minutes=brk), end_reason='back')
        return p

    def one_day(self, day, **kw):
        """Every working day on time and in full, except this one, which is worked as described."""
        self.full_month(skip={day})
        self.work(day, **kw)

    def full_month(self, skip=()):
        for d in self.days:
            if d not in skip:
                self.work(d)

    def notice(self, day, kind, when=None, emp=None):
        return AttendanceNotice.objects.create(employee=emp or self.e, day=day, kind=kind, created_at=when or at(day, 9, 0))

    def judge(self):
        rules.evaluate_month(self.e, self.month)
        return {(f.day, f.kind): f for f in DayFine.objects.filter(employee=self.e)}


class LoginRuleTests(RulesCase):
    def test_a_full_month_on_time_has_no_fines(self):
        self.full_month()
        self.assertEqual(self.judge(), {})

    def test_up_to_fifteen_minutes_late_is_on_time(self):
        self.one_day(self.days[0], start=(11, 15), end=(20, 15))
        self.assertEqual(self.judge(), {})

    def test_fifteen_to_thirty_minutes_late_with_notice_is_excused(self):
        d = self.days[0]
        self.one_day(d, start=(11, 25), end=(20, 25))
        self.notice(d, 'late', at(d, 10, 0))
        f = self.judge()[(d, 'late')]
        self.assertTrue(f.excused)
        self.assertEqual((f.amount, f.charged, f.minutes), (Decimal('0'), False, 25))

    def test_the_same_lateness_without_a_notice_is_fined(self):
        d = self.days[0]
        self.one_day(d, start=(11, 25), end=(20, 25))
        f = self.judge()[(d, 'late')]
        self.assertFalse(f.excused)
        self.assertEqual(f.amount, FINE)
        self.assertTrue(f.charged)

    def test_a_notice_that_came_after_the_on_time_window_does_not_count(self):
        d = self.days[0]
        self.one_day(d, start=(11, 25), end=(20, 25))
        self.notice(d, 'late', at(d, 11, 20))
        self.assertTrue(self.judge()[(d, 'late')].charged)

    def test_after_half_past_is_fined_even_with_a_notice(self):
        d = self.days[0]
        self.one_day(d, start=(11, 40), end=(20, 40))
        self.notice(d, 'late', at(d, 9, 0))
        f = self.judge()[(d, 'late')]
        self.assertTrue(f.charged)
        self.assertIn('after the extra time', f.reason)

    def test_only_two_excused_days_a_month_the_third_is_fined(self):
        picked = self.days[:3]
        self.full_month(skip=set(picked))
        for d in picked:
            self.work(d, start=(11, 20), end=(20, 20))
            self.notice(d, 'late')
        got = self.judge()
        self.assertEqual([got[(d, 'late')].excused for d in picked], [True, True, False])
        self.assertEqual(got[(picked[2], 'late')].amount, FINE)

    def test_the_count_of_excused_days_is_in_day_order_whatever_order_things_are_judged(self):
        picked = self.days[:3]
        self.full_month(skip=set(picked))
        for d in reversed(picked):
            self.work(d, start=(11, 20), end=(20, 20))
            self.notice(d, 'late')
        self.assertEqual([self.judge()[(d, 'late')].excused for d in picked], [True, True, False])

    def test_a_person_with_no_fine_amount_is_judged_but_never_charged(self):
        type(self.e).objects.filter(pk=self.e.pk).update(fine_amount=Decimal('0'))
        self.e.refresh_from_db()
        d = self.days[0]
        self.one_day(d, start=(11, 40), end=(20, 40))
        f = self.judge()[(d, 'late')]
        self.assertFalse(f.charged)


class HoursRuleTests(RulesCase):
    def test_eight_hours_of_work_with_a_one_hour_break_is_enough(self):
        self.one_day(self.days[0], start=(11, 0), end=(20, 0), brk=60)
        self.assertEqual(self.judge(), {})

    def test_a_longer_day_makes_up_for_a_longer_break(self):
        self.one_day(self.days[0], start=(11, 0), end=(21, 0), brk=120)
        self.assertEqual(self.judge(), {})

    def test_less_than_eight_hours_without_notice_is_fined(self):
        d = self.days[0]
        self.one_day(d, start=(11, 0), end=(20, 0), brk=150)
        f = self.judge()[(d, 'short')]
        self.assertEqual((f.amount, f.minutes), (FINE, 90))

    def test_a_notice_before_the_day_ends_excuses_short_hours(self):
        d = self.days[0]
        self.one_day(d, end=(17, 0), brk=60)
        self.notice(d, 'short')
        f = self.judge()[(d, 'short')]
        self.assertTrue(f.excused)
        self.assertEqual(f.amount, Decimal('0'))

    def test_late_and_short_are_separate_fines_on_the_same_day(self):
        d = self.days[0]
        self.one_day(d, start=(11, 45), end=(18, 0), brk=60)
        self.assertEqual(sorted(k for _, k in self.judge()), ['late', 'short'])

    def test_the_required_time_follows_the_persons_own_hours_and_the_break_setting(self):
        self.assertEqual(rules.required_minutes(self.e), 480)
        type(self.e).objects.filter(pk=self.e.pk).update(logout_time=time(19, 0))
        self.e.refresh_from_db()
        self.assertEqual(rules.required_minutes(self.e), 420)


class AbsenceAndLeaveTests(RulesCase):
    def test_a_working_day_with_no_login_and_no_leave_is_fined(self):
        self.full_month(skip={self.days[4]})
        f = self.judge()[(self.days[4], 'absent')]
        self.assertEqual(f.amount, FINE)

    def test_weekends_are_never_judged(self):
        self.full_month()
        sat = next(d for d in (self.month + timedelta(days=i) for i in range(31)) if d.weekday() == 5 and d.month == self.month.month)
        self.assertNotIn((sat, 'absent'), self.judge())

    def test_approved_leave_ignores_login_and_hours(self):
        from crm.models import LeaveRequest
        d = self.days[2]
        self.full_month(skip={d})
        LeaveRequest.objects.create(employee=self.e, leave_type=LeaveType.objects.get(code__iexact='CL'), start_date=d, end_date=d,
                                    days=Decimal('1'), reason='Family function', status='approved', decided_by=self.u['manager'],
                                    decided_at=timezone.now())
        self.assertEqual(self.judge(), {})

    def test_a_pending_leave_does_not_excuse(self):
        from crm.models import LeaveRequest
        d = self.days[2]
        self.full_month(skip={d})
        LeaveRequest.objects.create(employee=self.e, leave_type=LeaveType.objects.get(code__iexact='CL'), start_date=d, end_date=d,
                                    days=Decimal('1'), reason='Maybe', status='pending')
        self.assertIn((d, 'absent'), self.judge())

    def test_a_half_day_marked_by_hr_is_not_judged(self):
        d = self.days[3]
        self.one_day(d, start=(11, 0), end=(15, 0), brk=0)
        Attendance.objects.create(employee=self.e, att_date=d, status='half_day', marked_by=self.u['hr'])
        self.assertEqual(self.judge(), {})

    def test_nothing_is_judged_before_the_start_date_or_without_times(self):
        CompanySettings.objects.filter(pk=CompanySettings.get().pk).update(attendance_rules_from=self.days[10])
        self.full_month(skip=set(self.days[:5]))
        self.assertTrue(all(d >= self.days[10] for d, _ in self.judge()))
        type(self.e).objects.filter(pk=self.e.pk).update(login_time=None, logout_time=None)
        self.e.refresh_from_db()
        self.assertEqual(rules.evaluate_month(self.e, self.month), [])

    def test_a_shift_is_used_when_the_person_has_no_times_of_their_own(self):
        from crm.models import Shift
        shift = Shift.objects.create(name='General', start_time=time(9, 0), end_time=time(18, 0))
        type(self.e).objects.filter(pk=self.e.pk).update(login_time=None, logout_time=None, shift=shift)
        self.e.refresh_from_db()
        self.assertEqual(rules.schedule(self.e), (time(9, 0), time(18, 0)))

    def test_rerunning_does_not_duplicate_and_picks_up_a_late_correction(self):
        d = self.days[1]
        self.full_month(skip={d})
        self.assertEqual(len(self.judge()), 1)
        self.assertEqual(len(self.judge()), 1)
        self.work(d)
        self.assertEqual(self.judge(), {})


class PayrollTests(RulesCase):
    def run_for_month(self):
        return runs.create_run(self.month, self.u['hr'])

    def slip(self, run):
        return run.payslips.get(employee=self.e)

    def test_fines_come_off_the_salary_and_show_as_a_deduction_line(self):
        self.full_month(skip={self.days[4]})                    # one day not logged in
        d = self.days[6]
        run_before = self.run_for_month()
        base = self.slip(run_before).net
        self.assertEqual(base, Decimal('38200.00') - FINE)
        self.assertEqual(self.slip(run_before).deductions, Decimal('3800.00') + FINE)
        line = next(l for l in self.slip(run_before).lines if l['code'] == 'fines')
        self.assertEqual((line['kind'], Decimal(line['amount'])), ('deduction', FINE))
        self.assertEqual(len(line['ids']), 1)

    def test_approval_takes_the_fines_and_a_second_run_does_not_charge_them_again(self):
        self.full_month(skip={self.days[4]})
        run = self.run_for_month()
        runs.submit(run, self.u['hr'])
        with self.captureOnCommitCallbacks(execute=True):
            approvals.approve(approvals.pending_for(run), self.u['owner'])
        fine = DayFine.objects.get(employee=self.e, kind='absent')
        self.assertEqual(fine.applied_run_id, run.pk)
        again = runs.create_run(india.month_start(india.today()), self.u['hr'])
        taken = [i for l in again.payslips.get(employee=self.e).lines if l['code'] == 'fines' for i in l['ids']]
        self.assertNotIn(fine.pk, taken)

    def test_reversing_the_run_gives_the_fines_back(self):
        self.full_month(skip={self.days[4]})
        run = self.run_for_month()
        runs.submit(run, self.u['hr'])
        with self.captureOnCommitCallbacks(execute=True):
            approvals.approve(approvals.pending_for(run), self.u['owner'])
        run.refresh_from_db()
        runs.reverse_run(run, self.u['owner'], 'Recalculating after a correction')
        self.assertIsNone(DayFine.objects.get(employee=self.e, kind='absent').applied_run_id)

    def test_the_books_stay_balanced_with_fines_in_the_run(self):
        self.full_month(skip={self.days[4], self.days[5]})
        run = self.run_for_month()
        runs.submit(run, self.u['hr'])
        with self.captureOnCommitCallbacks(execute=True):
            approvals.approve(approvals.pending_for(run), self.u['owner'])
        self.assertTrue(self.journal_balanced())

    def test_a_waived_fine_is_not_charged_and_the_reason_is_kept(self):
        self.full_month(skip={self.days[4]})
        rules.evaluate_month(self.e, self.month)
        fine = DayFine.objects.get(employee=self.e, kind='absent')
        rules.waive(fine, self.u['hr'], 'Was at a client site')
        self.assertEqual(self.slip(self.run_for_month()).net, Decimal('38200.00'))
        fine.refresh_from_db()
        self.assertEqual(fine.waived_reason, 'Was at a client site')
        self.assertTrue(AuditLog.objects.filter(action='attendance.fine_waived').exists())
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], title__startswith='Fine waived').exists())
        rules.evaluate_month(self.e, self.month)                 # recalculating does not bring it back
        self.assertTrue(DayFine.objects.get(pk=fine.pk).waived_at)

    def test_a_fine_already_in_a_payroll_run_cannot_be_waived(self):
        self.full_month(skip={self.days[4]})
        rules.evaluate_month(self.e, self.month)
        fine = DayFine.objects.get(employee=self.e, kind='absent')
        DayFine.objects.filter(pk=fine.pk).update(applied_run=self.run_for_month())
        fine.refresh_from_db()
        with self.assertRaises(rules.RulesError):
            rules.waive(fine, self.u['hr'], 'Changed my mind')

    def test_waiving_needs_a_reason(self):
        self.full_month(skip={self.days[4]})
        rules.evaluate_month(self.e, self.month)
        with self.assertRaises(rules.RulesError):
            rules.waive(DayFine.objects.get(employee=self.e, kind='absent'), self.u['hr'], ' ')

    def test_approved_leave_cuts_a_day_of_pay_even_when_the_leave_is_paid(self):
        from crm.models import LeaveRequest
        d = self.days[2]
        self.full_month(skip={d})
        LeaveRequest.objects.create(employee=self.e, leave_type=LeaveType.objects.get(code__iexact='CL'), start_date=d, end_date=d,
                                    days=Decimal('1'), reason='Wedding', status='approved')
        slip = self.slip(self.run_for_month())
        self.assertEqual(slip.lop_days, Decimal('1'))
        self.assertEqual(slip.paid_days, slip.working_days - 1)

    def test_with_the_company_setting_off_paid_leave_costs_nothing(self):
        from crm.models import LeaveRequest
        CompanySettings.objects.filter(pk=CompanySettings.get().pk).update(leave_cuts_pay=False)
        d = self.days[2]
        self.full_month(skip={d})
        LeaveRequest.objects.create(employee=self.e, leave_type=LeaveType.objects.get(code__iexact='CL'), start_date=d, end_date=d,
                                    days=Decimal('1'), reason='Wedding', status='approved')
        self.assertEqual(self.slip(self.run_for_month()).lop_days, Decimal('0'))

    def test_one_day_of_pay_is_the_salary_divided_by_the_working_days_of_that_month(self):
        from crm.models import LeaveRequest
        d = self.days[2]
        self.full_month(skip={d})
        LeaveRequest.objects.create(employee=self.e, leave_type=LeaveType.objects.get(code__iexact='CL'), start_date=d, end_date=d,
                                    days=Decimal('1'), reason='Wedding', status='approved')
        basic = next(Decimal(l['amount']) for l in self.slip(self.run_for_month()).lines if l['code'] == 'basic')
        self.assertEqual(basic, (Decimal('30000') * Decimal(len(self.days) - 1) / Decimal(len(self.days))).quantize(Decimal('0.01')))


class NoticeTests(RulesCase):
    def tomorrow(self):
        d = india.today() + timedelta(days=1)
        while not india.is_working_day(d):
            d += timedelta(days=1)
        return d

    def test_a_notice_for_a_future_day_is_saved_and_the_manager_is_told(self):
        d = self.tomorrow()
        rules.give_notice(self.e, self.u['sales'], kind='late', day=d, note='Doctor')
        self.assertTrue(AttendanceNotice.objects.filter(employee=self.e, day=d, kind='late').exists())
        self.assertTrue(Notification.objects.filter(user=self.u['manager']).exists())

    def test_one_notice_a_day_for_each_kind(self):
        d = self.tomorrow()
        rules.give_notice(self.e, self.u['sales'], kind='late', day=d)
        with self.assertRaises(rules.RulesError):
            rules.give_notice(self.e, self.u['sales'], kind='late', day=d)

    def test_too_late_and_the_past_are_refused(self):
        with self.assertRaises(rules.RulesError):
            rules.give_notice(self.e, self.u['sales'], kind='late', day=india.today() - timedelta(days=1))
        d = self.days[0] if self.days[0] > india.today() else self.tomorrow()
        with self.assertRaises(rules.RulesError):
            rules.give_notice(self.e, self.u['sales'], kind='late', day=d, now=at(d, 11, 30))

    def test_a_weekend_is_refused(self):
        d = india.today()
        while d.weekday() != 5:
            d += timedelta(days=1)
        with self.assertRaises(rules.RulesError):
            rules.give_notice(self.e, self.u['sales'], kind='late', day=d)


class JobAndPageTests(RulesCase):
    def test_the_nightly_job_records_fines_once_and_tells_the_person_once(self):
        self.full_month(skip={self.days[4]})
        now = at(india.month_end(self.month) + timedelta(days=2), 3, 0)
        self.assertGreaterEqual(rules.nightly(now), 1)
        told = Notification.objects.filter(user=self.u['sales'], event_type='attendance_fine')
        self.assertTrue(told.filter(title__contains=f'{self.days[4]:%d %b}').exists())
        count = told.count()
        self.assertEqual(rules.nightly(now), 0)
        self.assertEqual(told.count(), count)

    def test_nothing_happens_until_the_rules_are_switched_on(self):
        CompanySettings.objects.filter(pk=CompanySettings.get().pk).update(attendance_rules_from=None)
        self.assertEqual(rules.nightly(), 0)
        self.assertEqual(rules.evaluate_month(self.e, self.month), [])

    def test_the_owner_is_never_judged(self):
        from crm.models import Employee
        o = Employee.objects.create(user=self.u['owner'], code='E900', name='Owner', work_email='o@co.test', joining_date=date(2025, 1, 1),
                                    login_time=time(10, 0), logout_time=time(19, 0), fine_amount=FINE)
        self.assertFalse(rules.applies(o))

    def test_my_time_shows_the_rules_and_the_fines(self):
        self.full_month(skip={self.days[4]})
        rules.evaluate_month(self.e, self.month)
        self.login('sales')
        r = self.client.get(reverse('crm:my_time'))
        self.assertContains(r, 'Attendance rules')
        self.assertContains(r, 'Tell us in advance')

    def test_a_person_posts_a_notice_through_the_page(self):
        self.login('sales')
        d = india.today() + timedelta(days=1)
        while not india.is_working_day(d):
            d += timedelta(days=1)
        r = self.client.post(reverse('crm:attendance_notice'), {'kind': 'short', 'day': d.isoformat(), 'note': 'Bank visit'})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(AttendanceNotice.objects.filter(employee=self.e, day=d, kind='short').exists())

    def test_hr_sees_the_fines_page_and_can_waive(self):
        self.full_month(skip={self.days[4]})
        self.login('hr')
        url = reverse('crm:fines') + f'?month={self.month:%Y-%m}'
        self.assertContains(self.client.get(url), 'Attendance fines')
        fine = DayFine.objects.get(employee=self.e, kind='absent')
        self.client.post(url, {'fine': fine.pk, 'reason': 'Client visit, approved by phone'})
        fine.refresh_from_db()
        self.assertIsNotNone(fine.waived_at)

    def test_an_executive_cannot_open_the_fines_page_or_waive(self):
        self.full_month(skip={self.days[4]})
        rules.evaluate_month(self.e, self.month)
        self.login('sales')
        self.assertEqual(self.client.get(reverse('crm:fines')).status_code, 403)
        fine = DayFine.objects.get(employee=self.e, kind='absent')
        self.assertEqual(self.client.post(reverse('crm:fines'), {'fine': fine.pk, 'reason': 'Please remove it'}).status_code, 403)
        fine.refresh_from_db()
        self.assertIsNone(fine.waived_at)

    def test_the_employee_form_saves_times_and_the_fine_amount_and_rejects_half_a_schedule(self):
        from crm.modules.hr.forms import EmployeeForm
        data = {'code': 'E002', 'name': 'Sales', 'work_email': 'sales@co.test', 'employment_type': 'full_time', 'joining_date': '2025-01-01',
                'login_time': '10:30', 'logout_time': '19:30', 'fine_amount': '300'}
        form = EmployeeForm(data, instance=self.e, can_see=lambda g: True)
        form.full_clean()
        self.assertNotIn('logout_time', form.errors)
        self.assertNotIn('login_time', form.errors)
        half = EmployeeForm({**data, 'logout_time': ''}, instance=self.e, can_see=lambda g: True)
        half.full_clean()
        self.assertTrue(half.non_field_errors())

    def test_people_on_approved_leave_are_not_given_new_leads(self):
        from crm.models import LeaveRequest, UserProfile
        from crm.modules.leads import services as leads
        UserProfile.objects.filter(user=self.u['sales']).update(receives_leads=True)
        today = india.today()
        before = {p.user_id for p in leads.eligible_profiles()}
        self.assertIn(self.u['sales'].pk, before)
        LeaveRequest.objects.create(employee=self.e, leave_type=LeaveType.objects.get(code__iexact='CL'), start_date=today, end_date=today,
                                    days=Decimal('1'), reason='Away', status='approved')
        self.assertNotIn(self.u['sales'].pk, {p.user_id for p in leads.eligible_profiles()})
        self.assertEqual(rules.on_leave_ids([self.u['sales'].pk]), {self.u['sales'].pk})


class RegisterTests(RulesCase):
    """The Attendance page fills itself from logins; what HR marks still wins."""

    def row(self, day):
        return next(r for r in hs.day_register([self.e], day) if r['e'].pk == self.e.pk)

    def test_a_person_who_logged_in_shows_as_present_without_anyone_marking_them(self):
        d = self.days[0]
        self.work(d, start=(11, 40), end=(20, 40))
        r = self.row(d)
        self.assertEqual((r['status'], r['from_login'], r['check_in'], r['check_out'], r['late']),
                         ('present', True, time(11, 40), time(20, 40), True))
        self.assertFalse(Attendance.objects.filter(employee=self.e).exists())        # shown, not written: payroll is untouched

    def test_someone_still_working_today_is_present(self):
        today = india.today()
        WorkPeriod.objects.create(user=self.u['sales'], day=today, started_at=timezone.now(), last_activity_at=timezone.now())
        r = self.row(today)
        self.assertEqual((r['status'], r['still_working'], r['check_out']), ('present', True, None))

    def test_what_hr_marked_wins_over_the_login(self):
        d = self.days[0]
        self.work(d)
        Attendance.objects.create(employee=self.e, att_date=d, status='half_day', marked_by=self.u['hr'])
        self.assertEqual(self.row(d)['status'], 'half_day')

    def test_no_login_says_so(self):
        self.assertEqual(self.row(self.days[0])['empty'], 'No login')

    def test_the_page_and_the_dashboard_show_the_login(self):
        today = india.today()
        WorkPeriod.objects.create(user=self.u['sales'], day=today, started_at=timezone.now(), last_activity_at=timezone.now())
        self.login('hr')
        page = self.client.get(reverse('crm:attendance'))
        self.assertContains(page, 'from login')
        self.assertContains(page, 'still working')
        self.assertEqual(self.client.get(reverse('crm:hr_dashboard')).status_code, 200)

    def history(self):
        return {r['day']: r for r in hs.attendance_history(self.e)}

    def recent_working_days(self, n):
        today = india.today()
        return india.working_days_list(today - timedelta(days=21), today - timedelta(days=1))[-n:]

    def test_the_employee_tab_lists_logins_missed_days_and_what_hr_marked(self):
        a, b, c = self.recent_working_days(3)
        self.work(a, start=(11, 40), end=(20, 40))
        Attendance.objects.create(employee=self.e, att_date=c, status='half_day', marked_by=self.u['hr'])
        h = self.history()
        self.assertEqual((h[a]['status'], h[a]['from_login'], h[a]['late']), ('present', True, True))
        self.assertEqual(h[b]['empty'], 'No login')
        self.assertEqual(h[c]['status'], 'half_day')
        self.assertEqual(list(h), sorted(h, reverse=True))

    def test_days_off_and_days_before_logins_were_recorded_are_left_out(self):
        a, b = self.recent_working_days(2)
        self.work(b)
        h = self.history()
        self.assertNotIn(a, h)                                           # nothing was recording yet
        self.assertFalse([d for d in h if d.weekday() >= 5])

    def test_nobody_is_late_on_a_day_off(self):
        sat = india.today() - timedelta(days=1)
        while sat.weekday() != 5:
            sat -= timedelta(days=1)
        self.work(sat, start=(14, 0), end=(16, 0), brk=0)
        r = self.history()[sat]
        self.assertEqual((r['status'], r['late']), ('present', False))

    def test_the_tab_opens_and_shows_the_login(self):
        today = india.today()
        WorkPeriod.objects.create(user=self.u['sales'], day=today, started_at=timezone.now(), last_activity_at=timezone.now())
        for who in ('hr', 'sales'):
            self.login(who)
            page = self.client.get(reverse('crm:employee_detail', args=[self.e.pk]) + '?tab=attendance')
            self.assertContains(page, 'from login')
            self.assertContains(page, 'still working')
