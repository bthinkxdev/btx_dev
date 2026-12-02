# Sales control: assignment, legacy backlog, Close Day, live board and click tracking

This is how the sales team is controlled, how to switch each part on, and what is proven versus only recorded.

## What each part does

| Part | What it does | Where |
| --- | --- | --- |
| Lead assignment | A new lead always goes to someone. Round-robin among people under their open-lead limit (only the **active** pool counts), people clocked in first. If everyone is at the limit it goes to the least loaded person (rule `overflow`) and managers are told. It stays unassigned only if nobody is eligible. | `crm/modules/leads/services.py` |
| Legacy pool | Old overdue leads move to a separate pool. They keep their owner and history but are outside the daily workload, the limit, the escalations, My Day and the Close Day gate. A small batch per person is released each working morning. | `crm/modules/leads/pool.py`, command `crm_legacy_pool` |
| Close Day | Before signing out a salesperson closes the day. Soft for the first week, then hard. | `crm/modules/closeday/` |
| Screenshot evidence | If every follow-up due today was moved to another day, screenshots of calls or chats are required. A manager accepts or rejects them. | Close Day page, Live board |
| Live board | Managers see working, on break, closed, items left, overdue, backlog and unlogged presses; refreshed every 30 seconds. | `/crm/live/` |
| Click tracking | The Call and WhatsApp icons work as before (they open the phone or WhatsApp). Each press is also recorded as intent, and the activity logged next is linked to it. | `ContactIntent` |

## The Close Day rule

The gate looks only at bounded work, never at the backlog:

1. Follow-ups **due today** on active-pool leads must be done (with a next step and date) or moved to another day with a reason.
2. Leads **newly assigned or created** (last `closeday_new_lead_days` days, default 2) must have a first contact logged. An attempt that did not connect counts once it is logged.
3. If **all** of today's follow-ups were moved and none done, the person uploads `closeday_evidence_min` (default 2, never more than the number moved) screenshots.

Not part of the gate: older overdue follow-ups, legacy-pool leads, pressed-but-unlogged call buttons (shown to managers only).

Modes (Administration, Policy, "Close Day and the legacy backlog"): **off**, **soft** (everything recorded, nothing blocks, managers are told what was left), **hard** (signing out needs a closed day). A manager can close someone's day with a written reason. The daily report is made only after the day is closed and signed out, and carries a "Close day" line with the counts.

A day that had a working period and was never closed (browser closed, idle sign-out) is recorded as **missed** by the nightly job and the manager is told. It never blocks the next day.

## Rolling out

```bash
python manage.py migrate                      # or: python scripts/safe_migrate.py --apply
python manage.py crm_legacy_pool              # dry run: shows how many leads would move and for whom
python manage.py crm_legacy_pool --apply      # move leads whose next follow-up date is older than 7 days
python manage.py crm_closeday start           # soft launch; the nightly job turns it hard after closeday_soft_days (7)
python manage.py crm_closeday status
```

Different cut-off: `crm_legacy_pool --older-than-days 14`. Undo everything: `crm_legacy_pool --undo`. Release a batch now: `crm_legacy_pool --release`.
Switch hard early: `crm_closeday hard`. Switch off: `crm_closeday off`.

Scheduled jobs (already in `crm_run_jobs`): `leads.legacy_release` (daily), `closeday.nightly` (daily: soft to hard, missed days), `closeday.remind` (every 30 minutes; one reminder an hour before the end of the working day to people clocked in with items left).

Settings: people receiving leads need **Receives auto-assigned leads** on their profile. `default_open_lead_cap` now counts active leads only.

## What a click proves

The CRM opens WhatsApp or the dialler; what happens after that is on the person's phone, and the CRM cannot see it. A press is therefore **intent only**. It is linked to the activity logged next, and presses never followed by a logged activity are shown to managers (not to block anyone). The proof that work happened is the logged activity and, when every follow-up was moved, the screenshots on Close Day.

There is no WhatsApp Business API or cloud-calling integration. If you ever want verified contact, that is a separate decision with its own provider accounts.

## Limits to know

- The Close Day soft launch length and the legacy quota are company settings; change them without a deploy.
- Evidence screenshots are private files served only to the owner and the managers who can see that person.
