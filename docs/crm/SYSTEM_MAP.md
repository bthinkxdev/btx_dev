# BThinkX Business OS: system map

How the modules connect. Each arrow below is a function in the code, not a manual step, so you can follow a record from
first contact to the ledger. It is checked every night by the integrity checks in `crm/core/integrity.py`.

## Apps and modules

| App | What it holds |
|---|---|
| `crm` | The Business OS. One folder per module in `crm/modules/`, all models in `crm/models/`, shared rules in `crm/core/`. |
| `teamchat` | Staff chat: channels, direct messages, threads, record cards, live delivery (`btx-chat` service). |
| `pages` | The public website, careers, webinars and offers. |
| `leadfinder` | Admin tool that finds prospects and adds them as leads. |

| Area | Modules (`crm/modules/…`) |
|---|---|
| Sell | `leads`, `sales` (pipeline), `quotations`, `webinars`, `chatbot` (website chat) |
| Customers | `clients`, `contracts`, `deliverables` (monthly plans), `portal` (the customer's own login) |
| Deliver | `studio` (Task Centre), `projects` (portfolio and support tickets), `works` |
| Money | `billing` (invoices, credit notes), `payments`, `expenses`, `accounting` (ledger, reports) |
| People | `hr`, `payroll`, `worktime` (attendance, breaks), `performance`, `careers` |
| Run the business | `common` (search, My Day, notifications), `signoff`, `teamday`, `reports`, `desk` (BEE), `mcpconnect`, `administration`, `auth` |

## Lead to cash

```
Lead (L-123) ──mark_won──► Client ──► Quotation ──accept──► Contract ──activate──► Billing schedule ──► Invoice ──► Payment
   leads.services.mark_won   clients.services.client_from_lead     contracts.services.activate      contracts.services.invoice_for_row
                                    quotations.services.accept → mark_converted                     payments allocate → invoice balance
```

- **Lead to client:** `leads.services.mark_won` creates the client with `clients.services.client_from_lead`, unless a
  client is chosen, and moves the lead's quotations onto it. The client page shows the lead number (Origin and Deals).
- **Quotation to contract, invoice or project:** accepting a quotation (`quotations.services.accept`) lets it become a
  contract, an invoice or a project. Each of those calls `mark_converted`, so a quotation is never used twice.
- **Contract to delivery:** `contracts.services.activate` builds the billing schedule (`generate_schedule`) and the
  monthly plan (`deliverables.contract_activated`). The contract page shows "Work under this contract": the plan, its
  tasks and how much of this month is used.
- **Contract to billing:** each billing schedule row becomes an invoice (`invoice_for_row`). The nightly job
  `generate_recurring_invoices` makes the ones that are due. Integrity check: no period is invoiced twice.
- **Billing to accounting:** issuing, cancelling and paying all go through the posting queue (`core.posting.enqueue`),
  and `core.posting_rules.HANDLERS` writes the journal. Integrity checks: journals balance, the trial balance agrees,
  receivables match open invoices, payments are never over-allocated, and invoice numbers have no gaps.
- **Customer portal:** a client login (`ClientAccess`) sees its tasks, plan usage, issued invoices with PDF download,
  payments received and contracts (`portal`). Drafts and other customers' records are never shown.

## Work (Task Centre)

```
Request or task ──assign──► Designer ──Draft 1…6──► Internal review ──► Client review ──approve──► Production files ──► Delivered
                                                     (questions, references, pins on the image, time tracking on every step)
```

- **Plan limit:** each task made by hand takes the next free place in the client's monthly plan
  (`studio.services._count_against_plan`). Beyond the limit it is still created, marked as an extra to decide.
- **Chasing:** questions, waiting production files and work ready to deliver are reminded after 1 day and escalated after 3.

## Hire to retire

```
Employee ──create_employee──► Login and roles ──► Attendance and leave ──► Payroll run ──approve/pay──► Journal
   hr.services.create_employee                      worktime                payroll.runs      posting_rules.payroll_*
Offboarding ──initiate_offboarding → complete_exit──► open leads, tasks, tickets, clients and contracts move to the manager
```

## Expenses

```
Expense ──submit──► Approval ──► expense_approved journal ──pay──► expense_paid journal
   expenses.services.submit       core.approvals                  expenses.services.pay
```

## Team Chat and records

Team Chat is text only: messages, threads, files, voice notes and polls, with no calls.

- **Discussions:** every record page has a "Discuss" button, giving one discussion thread per record that follows the
  record's access rules.
- **Record cards:** in a message, `#` attaches any lead (also by its number, "L-12"), client, invoice, quotation,
  contract, project, payment, expense, ticket, task or employee. People who may not open the record see neither its card
  nor its name.
- **Record timeline** (`teamchat/timeline.py`): when a milestone is written to the audit log (a lead won or moved, a
  quotation sent or accepted, a contract activated or ended, an invoice issued, a payment verified, a ticket or expense
  moving on), a line is posted in that record's discussion and in its customer's discussion, if somebody has started one.
  HR events are never posted.
- **Channel feeds** (`teamchat/autopost.py`): a channel can switch on new leads, deals won, contracts started, invoices
  issued, payments received, new support tickets, expenses waiting for approval and Task Centre updates. All are off
  until someone turns them on.
- **From chat back to the record:** any message can become a Task Centre task, or be saved as a note on the lead it is
  about. The note goes on the lead's history, which the customer page also shows.

## Nightly integrity checks

`crm/core/integrity.py` runs every night. The money checks fail the job, and the operational gaps alert the owners:

- open leads without a follow-up or an owner;
- customers with a disabled owner;
- monthly contracts without a plan or billing;
- work with nobody on it;
- staff logins without an HR record;
- wins without a customer;
- quiet customers.
