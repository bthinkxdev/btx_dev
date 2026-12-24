# End-of-day sign-off and Team today

## The rule

When **Administration → Policy → End-of-day sign-off** is on, everyone whose time is tracked (all staff except administrators) asks for
their day to be signed off before they sign out. "Sign out" becomes **Request sign-off** until the day is approved.

1. The person writes what they did, what is pending and what is blocking them, and can attach up to 10 files (screenshots, test reports).
2. The request goes to their manager. If the manager is on approved leave or marked unavailable, it goes to the manager above them,
   and so on up; with nobody in the chain, to the owners. The person and the reviewer are notified.
3. The reviewer sees the day as it was when asked: working time, every task the person holds or coordinated today (status, deadline,
   time spent, files added, test result), and for salespeople the calls by outcome, follow-ups due today and what happened to them, new
   leads not yet contacted, unlogged Call and WhatsApp presses and this month's targets against achievement.
4. **Approve** ends the working day at the time of the request (not the approval) and signs the person out everywhere.
   **Return** needs a reason; the person fixes it and asks again. Every round is kept.
5. A request waiting longer than the limit (default 30 minutes) also goes to the reviewer's own manager, once.
6. After midnight, a day that was worked but never signed off is recorded as **missed** and the reviewer gets one list.

Someone who never started their day, or is on approved leave, has nothing to sign off and can always sign out.

## Pages

| Page | Who | Address |
| --- | --- | --- |
| Sign off my day | everyone tracked | `/crm/sign-off/` |
| Sign-offs (queue) | managers | `/crm/sign-offs/` |
| Team today | people with the team attendance view | `/crm/team/today/` |
| Daily report | the same | `/crm/team/report/` |

**Team today** is the operations manager's checklist (sections A–J, morning preparation to final closure). Each item can be ticked
(the time is kept) and shows a live figure from the module it is about, linked to that page. Below it: everyone by department with their
working state, tasks and sales numbers, and today's sign-off.

**Daily report**: one a day. The manager writes the unresolved issues, the decisions for the CEO and tomorrow's priorities, then sends
it. It goes to the author's manager (the CEO), as a notification and an email, with the department figures frozen at that moment.
A sent report does not change.

## Code

`crm/modules/signoff/` (services, review snapshot, views, jobs `signoff.escalate` every 5 minutes and `signoff.nightly` daily),
`crm/modules/teamday/` (checklist, figures, services, views). Models: `DaySignoff`, `SignoffRound`, `SignoffFile`, `ChecklistTick`,
`TeamDayReport`. Settings: `signoff_required`, `signoff_escalate_minutes`, `signoff_new_lead_days`.
