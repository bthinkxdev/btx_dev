"""Attendance rules: late login, hours worked, days not logged in, and the fines that go to payroll.

The rules, in plain words (all times are the person's own; the minutes are company settings):

* Each person has a start time and an end time (own times, else their shift). Nothing is judged without them.
* Logged in within 15 minutes of the start: on time.
* Between 15 and 30 minutes late: excused if they told us before the 15 minutes ran out, but only for two days a month.
  A third day, a day without notice, or anyone later than 30 minutes is fined.
* Hours to work = the day's length minus the allowed break (9 hours - 1 hour = 8 hours). Staying longer makes up for a long
  break, so only the hours actually worked are counted. Fewer hours without telling us in advance is fined.
* A working day with no login and no leave is fined once.
* An approved leave, a half day or a holiday is never judged. Saturday and Sunday are not working days.

A fine is the amount set on the person's staff record, once per broken rule per day. Nothing is judged before the start date in
the company settings. Everything here is recalculated from the records (logins, leave, notices), so a late approval or a
correction is picked up; only waivers and notices are stored by hand, and a fine already taken into a payroll run is never changed."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from crm.core import audit, india, notify
from crm.models import (Attendance, AttendanceNotice, CompanySettings, DayFine, Employee, LeaveRequest)

EXEMPT_STATUSES = ('leave', 'half_day', 'holiday', 'weekly_off')
LIVE_STATUSES = ('onboarding', 'active', 'on_notice')


class RulesError(Exception):
    pass


def schedule(emp: Employee):
    """(start, end) times for this person, or None when the rules do not apply to them."""
    if emp.login_time and emp.logout_time and emp.logout_time > emp.login_time:
        return emp.login_time, emp.logout_time
    if emp.shift_id and emp.shift.end_time > emp.shift.start_time:
        return emp.shift.start_time, emp.shift.end_time
    return None


def required_minutes(emp: Employee, company=None) -> int:
    """Hours to work in a day: its length less the allowed break."""
    sched = schedule(emp)
    if not sched:
        return 0
    company = company or CompanySettings.get()
    length = (datetime.combine(date.min, sched[1]) - datetime.combine(date.min, sched[0])).seconds // 60
    return max(length - company.break_allowed_minutes, 0)


def applies(emp: Employee, company=None) -> bool:
    from crm.modules.worktime import services as wt
    company = company or CompanySettings.get()
    return bool(company.attendance_rules_from and emp.user_id and emp.status in LIVE_STATUSES and schedule(emp) and wt.tracked(emp.user))


def _at(day: date, t: time) -> datetime:
    return timezone.make_aware(datetime.combine(day, t))


def _fmt(minutes: int) -> str:
    return f'{minutes // 60}h {minutes % 60:02d}m' if minutes >= 60 else f'{minutes} min'


def leave_days(emp: Employee, start: date, end: date) -> set:
    """Every day in the range covered by an approved leave, including a half day of leave."""
    days = set()
    for r in LeaveRequest.objects.filter(employee=emp, status='approved', start_date__lte=end, end_date__gte=start):
        d = max(r.start_date, start)
        while d <= min(r.end_date, end):
            days.add(d)
            d += timedelta(days=1)
    return days


def on_leave_ids(user_ids, day: date | None = None) -> set:
    """Of these users, who is on approved leave on that day (default today). Used to stop leads and gates for people who are away."""
    day = day or india.today()
    return set(LeaveRequest.objects.filter(employee__user_id__in=list(user_ids), status='approved', start_date__lte=day, end_date__gte=day)
               .values_list('employee__user_id', flat=True))


def _judge(emp: Employee, month: date, company, now) -> dict:
    """The verdict for every judged day of the month so far: {(day, kind): dict(minutes, excused, reason)}."""
    from crm.modules.worktime import services as wt
    sched = schedule(emp)
    first = max(month, company.attendance_rules_from, emp.joining_date)
    last = min(india.month_end(month), timezone.localtime(now).date() - timedelta(days=1))
    if emp.last_working_day:
        last = min(last, emp.last_working_day)
    if last < first:
        return {}
    days = wt.range_summaries([emp.user_id], first, last, now).get(emp.user_id, {})
    away = leave_days(emp, first, last)
    status = dict(Attendance.objects.filter(employee=emp, att_date__range=(first, last)).values_list('att_date', 'status'))
    notices = {(n.day, n.kind): n for n in AttendanceNotice.objects.filter(employee=emp, day__range=(first, last))}
    need = required_minutes(emp, company)
    out, excused_used = {}, 0
    for d in india.working_days_list(first, last):
        if d in away or status.get(d) in EXEMPT_STATUSES:
            continue
        s = days.get(d)
        if not s or not s['periods']:
            out[(d, 'absent')] = {'minutes': 0, 'excused': False, 'reason': 'Not logged in and no leave'}
            continue
        start = _at(d, sched[0])
        on_time_until = start + timedelta(minutes=company.late_grace_minutes)
        excuse_until = on_time_until + timedelta(minutes=company.late_notice_minutes)
        login = s['first_in']
        if login > on_time_until:
            late = int((login - start).total_seconds() // 60)
            notice = notices.get((d, 'late'))
            told = bool(notice and notice.created_at <= on_time_until)
            if login <= excuse_until and told and excused_used < company.late_notices_per_month:
                excused_used += 1
                out[(d, 'late')] = {'minutes': late, 'excused': True,
                                    'reason': f'{_fmt(late)} late, told in advance ({excused_used} of {company.late_notices_per_month} this month)'}
            else:
                why = ('after the extra time' if login > excuse_until else
                       'no notice before the on-time window ended' if not told else f'the {company.late_notices_per_month} excused days are used')
                out[(d, 'late')] = {'minutes': late, 'excused': False, 'reason': f'{_fmt(late)} late, {why}'}
        worked = s['worked'] // 60
        if need and worked < need:
            notice = notices.get((d, 'short'))
            told = bool(notice and notice.created_at <= _at(d, sched[1]))
            out[(d, 'short')] = {'minutes': need - worked, 'excused': told,
                                 'reason': f'Worked {_fmt(worked)} of {_fmt(need)}' + (', told in advance' if told else ', no notice')}
    return out


def evaluate_month(emp: Employee, month: date, now=None) -> list:
    """Work out the month so far and bring the stored rows in line. Waivers and rows already taken into payroll are never touched."""
    company = CompanySettings.get()
    month = india.month_start(month)
    now = now or timezone.now()
    verdict = _judge(emp, month, company, now) if applies(emp, company) else {}
    existing = {(f.day, f.kind): f for f in DayFine.objects.filter(employee=emp, day__range=(month, india.month_end(month)))}
    with transaction.atomic():
        for key, row in existing.items():
            if key not in verdict and not row.applied_run_id and not row.waived_at:
                row.delete()
        for (d, kind), v in verdict.items():
            amount = Decimal('0') if v['excused'] else emp.fine_amount
            row = existing.get((d, kind))
            if row is None:
                DayFine.objects.create(employee=emp, day=d, kind=kind, minutes=v['minutes'], amount=amount, excused=v['excused'], reason=v['reason'])
            elif not row.applied_run_id and not row.waived_at:
                if (row.minutes, row.amount, row.excused, row.reason) != (v['minutes'], amount, v['excused'], v['reason']):
                    DayFine.objects.filter(pk=row.pk).update(minutes=v['minutes'], amount=amount, excused=v['excused'], reason=v['reason'])
    return list(DayFine.objects.filter(employee=emp, day__range=(month, india.month_end(month))))


def pending_fines(emp: Employee, up_to: date):
    """Fines that belong in the next payroll: charged, not waived, not yet taken from any salary."""
    return [f for f in DayFine.objects.filter(employee=emp, day__lte=up_to, applied_run__isnull=True, excused=False, waived_at__isnull=True,
                                              amount__gt=0)]


def nightly(now=None) -> int:
    """Judge this month (and last month in its first days) for everyone, and tell people about new fines once."""
    company = CompanySettings.get()
    if not company.attendance_rules_from:
        return 0
    now = now or timezone.now()
    today = timezone.localtime(now).date()
    months = [india.month_start(today)]
    if today.day <= 3:
        months.append(india.month_start(today - timedelta(days=5)))
    told = 0
    for emp in Employee.objects.filter(status__in=LIVE_STATUSES, user__isnull=False).select_related('user', 'shift'):
        if not applies(emp, company):
            continue
        for m in months:
            for f in evaluate_month(emp, m, now):
                if f.charged and not f.notified:
                    notify.notify([emp.user], f'Fine of ₹{f.amount:,.0f} for {f.day:%d %b}', body=f'{f.get_kind_display()}: {f.reason}',
                                  url=reverse('crm:my_time'), event_type='attendance_fine', level='warning', dedupe_key=f'fine:{f.pk}')
                    DayFine.objects.filter(pk=f.pk).update(notified=True)
                    told += 1
    return told


# ---------------------------------------------------------------- notices and waivers

def give_notice(emp: Employee, actor, *, kind: str, day: date, note: str = '', now=None) -> AttendanceNotice:
    company = CompanySettings.get()
    now = now or timezone.now()
    sched = schedule(emp)
    if kind not in ('late', 'short') or sched is None:
        raise RulesError('Your login and logout times are not set yet. Ask HR.')
    if day < timezone.localtime(now).date():
        raise RulesError('A notice has to come before the day.')
    if not india.is_working_day(day):
        raise RulesError('That day is not a working day.')
    if kind == 'late' and now > _at(day, sched[0]) + timedelta(minutes=company.late_grace_minutes):
        raise RulesError('It is too late to tell us in advance for that day.')
    if kind == 'short' and now > _at(day, sched[1]):
        raise RulesError('The day is already over.')
    row, created = AttendanceNotice.objects.get_or_create(employee=emp, day=day, kind=kind, defaults={'note': note[:300], 'created_at': now})
    if not created:
        raise RulesError('You already told us about this day.')
    audit.log('attendance.notice', emp, actor=actor, changes={'day': day, 'kind': kind}, reason=note)
    boss = emp.manager.user if emp.manager_id and emp.manager.user_id else None
    if boss:
        notify.notify([boss], f'{emp.name}: {row.get_kind_display().lower()} on {day:%d %b}', body=note, url=reverse('crm:person_time', args=[emp.user_id]),
                      event_type='attendance_notice')
    return row


def waive(fine: DayFine, actor, reason: str) -> DayFine:
    if len(reason.strip()) < 5:
        raise RulesError('Give a reason.')
    if fine.applied_run_id:
        raise RulesError('This fine is already in a payroll run. Correct it with a payroll adjustment.')
    if fine.waived_at:
        raise RulesError('Already waived.')
    DayFine.objects.filter(pk=fine.pk).update(waived_by=actor, waived_at=timezone.now(), waived_reason=reason.strip()[:300])
    audit.log('attendance.fine_waived', fine.employee, actor=actor, changes={'day': fine.day, 'kind': fine.kind, 'amount': str(fine.amount)}, reason=reason)
    if fine.employee.user_id:
        notify.notify([fine.employee.user], f'Fine waived for {fine.day:%d %b}', body=reason, url=reverse('crm:my_time'), event_type='attendance_fine')
    fine.refresh_from_db()
    return fine


# ---------------------------------------------------------------- what a person sees

def month_view(emp: Employee, month: date, now=None) -> dict:
    """The small summary on My time and the performance profile."""
    company = CompanySettings.get()
    rows = evaluate_month(emp, month, now) if applies(emp, company) else list(DayFine.objects.filter(
        employee=emp, day__range=(india.month_start(month), india.month_end(month))))
    late = [f for f in rows if f.kind == 'late']
    return {
        'rows': rows, 'late_days': len(late), 'excused': sum(f.excused for f in late),
        'excused_left': max(company.late_notices_per_month - sum(f.excused for f in late), 0),
        'short_days': sum(f.kind == 'short' for f in rows), 'absent_days': sum(f.kind == 'absent' for f in rows),
        'fines': sum((f.amount for f in rows if f.charged), Decimal('0')), 'fine_count': sum(f.charged for f in rows),
        'waived': sum(bool(f.waived_at) for f in rows),
    }


def today_view(emp: Employee, now=None) -> dict | None:
    """Where the person stands today: schedule, deadlines, notices already given."""
    from crm.modules.worktime import services as wt
    company = CompanySettings.get()
    sched = schedule(emp)
    if not applies(emp, company):
        return None
    now = now or timezone.now()
    day = timezone.localtime(now).date()
    start = _at(day, sched[0])
    s = wt.day_summary(emp.user, day, now)
    notices = set(AttendanceNotice.objects.filter(employee=emp, day=day).values_list('kind', flat=True))
    from crm.models.worktime import fmt_hm
    return {'start': sched[0], 'end': sched[1], 'need_text': fmt_hm(required_minutes(emp, company) * 60), 'worked_text': fmt_hm(s['worked']), 'on_time_until': (start + timedelta(minutes=company.late_grace_minutes)).time(),
            'extra_until': (start + timedelta(minutes=company.late_grace_minutes + company.late_notice_minutes)).time(),
            'need_minutes': required_minutes(emp, company), 'worked_minutes': s['worked'] // 60, 'first_in': s['first_in'],
            'working_day': india.is_working_day(day), 'on_leave': day in leave_days(emp, day, day),
            'notices': notices, 'fine_amount': emp.fine_amount, 'grace': company.late_grace_minutes, 'break_minutes': company.break_allowed_minutes,
            'extra': company.late_notice_minutes, 'limit': company.late_notices_per_month}
