# Attendance rules, fines, leave and pay

How lateness, short days and absence are judged, how fines reach the salary, and how leave cuts pay. One set of rules for everyone; only each person's times and fine amount differ.

## The rules

| Rule | What happens |
| --- | --- |
| Each person has a start time and an end time | Set on the staff record (Employees, edit): **Must log in by**, **Day ends at**, **Fine per incident**. If those are empty the person's shift is used. With neither, nothing is judged for them. |
| Logged in within 15 minutes of the start | On time. (11:00 start: on time until 11:15.) |
| 15 to 30 minutes late | Excused only if the person told us **before the on-time window ended** (before 11:15), and only for **2 days a month**. The third day, or a day without notice, is fined. |
| More than 30 minutes late | Fined, notice or not. |
| Hours to work | The length of the day minus the allowed break: 9 hours minus 1 hour break is **8 hours**. Working longer makes up for a longer break; only real working time is counted. |
| Fewer hours | Fined, unless the person told us before the day ended. |
| A working day with no login and no leave | Fined once. No automatic loss of pay (HR marks Absent if pay should be cut). |
| Approved leave, a half day marked by HR, a holiday, a weekend | Never judged. Login and hours are ignored. |
| Working days | Monday to Friday, less holidays (and any Saturday HR makes a working day). |

The numbers (15, 15, 2, 60 minutes) are company settings: Administration, Policy, **Attendance, fines and leave pay**.

A fine is the person's own **Fine per incident**, charged once for each broken rule on a day. Late and short on the same day are two fines. A person whose amount is 0 is judged and shown but never charged.

## From fine to salary

1. A nightly job (`hr.attendance_rules`) judges the month up to yesterday and records one row per broken rule. The person is told once about each fine.
2. Rows are always recalculated from the real records (logins, leave, notices), so a late approval or correction is picked up. Only notices and waivers are stored by hand.
3. HR can **waive** a fine with a reason (HR, Attendance fines). Waived fines stay on record and never come back.
4. A payroll run takes every unwaived fine that is not in an earlier run, as one **Attendance fines** deduction on the payslip. On approval the fines are marked as taken; reversing a run gives them back. A fine already in an approved run cannot be waived; correct it with a payroll adjustment.
5. In the books a fine reduces the salary expense. It is not posted to statutory dues.

The person sees every day, reason and result on **My time**, and the performance profile shows late logins (with excused count), short days and fines for the period.

## Leave and pay

Employees apply on the Leave page. HR and administrators (and the person's manager) see pending requests in HR approvals and approve or reject with a comment. The employee sees the status on the Leave page and is notified.

**An approved leave day cuts one day of pay**, including paid leave types (CL, SL, EL). One day of pay is the monthly salary divided by the working days of that month. Half-days HR marks cut half a day. This is the setting *An approved leave day cuts one day of pay* (default on). Switch it off and only unpaid leave (LOP) cuts pay, as before.

On approved leave the person is also skipped for new lead assignment and has no end-of-day sign-off.

## Telling us in advance

On **My time**, "Tell us in advance": choose *I will log in late* or *I will work fewer hours*, the day, and an optional reason. A late notice must reach us before the on-time window of that day closes (before 11:15 for an 11:00 start). A short-day notice must come before the day ends. Past days and non-working days are refused. The manager is told.

## Rolling out

1. `python scripts/safe_migrate.py --apply` (migration `0033_attendance_rules`).
2. For each person: Employees, edit, set **Must log in by**, **Day ends at**, **Fine per incident**.
3. Administration, Policy, Attendance: set **Attendance rules start on** to the first day the rules should count. Nothing before that date is ever judged. Leave it empty to keep everything off.
4. Decide *An approved leave day cuts one day of pay*. It defaults to **on**, which changes how existing paid leave is paid from the next payroll run.

## Things worth knowing

- Owners and superadmins are not tracked, so they are never judged.
- People without a linked login (no user account) cannot be judged because there are no login records.
- A day is judged the morning after (yesterday and earlier), never while it is still running.
- A day that rolls past midnight is closed at midnight by the working-time job; the next period starts at the first activity.
- If someone logs out and back in, the **first** login of the day decides lateness and the total working time decides hours.
