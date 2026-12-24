# Sales control: assignment, legacy backlog and click tracking

This is how the sales team is controlled, how to switch each part on, and what is proven versus only recorded.

## What each part does

| Part | What it does | Where |
| --- | --- | --- |
| Lead assignment | A new lead always goes to someone. Round-robin among people under their open-lead limit (only the **active** pool counts), people clocked in first. If everyone is at the limit it goes to the least loaded person (rule `overflow`) and managers are told. It stays unassigned only if nobody is eligible. | `crm/modules/leads/services.py` |
| Legacy pool | Old overdue leads move to a separate pool. They keep their owner and history but are outside the daily workload, the limit, the escalations, My Day and the end-of-day sign-off. A small batch per person is released each working morning. | `crm/modules/leads/pool.py`, command `crm_legacy_pool` |
| Click tracking | The Call and WhatsApp icons work as before (they open the phone or WhatsApp). Each press is also recorded as intent, and the activity logged next is linked to it. | `ContactIntent` |

## The end of the day

Salespeople ask for their day to be signed off like everyone else. Their manager sees the follow-ups due today and what happened to them, new leads not yet contacted, calls by outcome, unlogged Call and WhatsApp presses and the month's targets. See [SIGNOFF.md](SIGNOFF.md).

## Rolling out

```bash
python manage.py migrate                      # or: python scripts/safe_migrate.py --apply
python manage.py crm_legacy_pool              # dry run: shows how many leads would move and for whom
python manage.py crm_legacy_pool --apply      # move leads whose next follow-up date is older than 7 days
```

Different cut-off: `crm_legacy_pool --older-than-days 14`. Undo everything: `crm_legacy_pool --undo`. Release a batch now: `crm_legacy_pool --release`.

Scheduled job (already in `crm_run_jobs`): `leads.legacy_release` (daily).

Settings: people receiving leads need **Receives auto-assigned leads** on their profile. `default_open_lead_cap` now counts active leads only.

## What a click proves

The CRM opens WhatsApp or the dialler; what happens after that is on the person's phone, and the CRM cannot see it. A press is therefore **intent only**. It is linked to the activity logged next, and presses never followed by a logged activity are shown to managers (not to block anyone). The proof that work happened is the logged activity, and any screenshots the person attaches to their sign-off.

There is no WhatsApp Business API or cloud-calling integration. If you ever want verified contact, that is a separate decision with its own provider accounts.

## Limits to know

- The legacy quota is a company setting; change it without a deploy.
