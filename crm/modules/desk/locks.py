"""What BEE may never change, enforced at the database.

Existing invoices, payment records and expenses cannot be edited or deleted through BEE, and history cannot be
rewritten or removed. New records and new log entries are fine. One effect of a new record is allowed: applying a new
payment moves the invoice's paid amount, balance and paid status, exactly as recording it on screen does. Blocking pages by address would miss side effects (a
payment form that also updates an invoice), so every statement sent to these tables is watched: just before the first
one that could alter an existing row the rows are copied, and afterwards they must still match. If they do not, the
caller's transaction is rolled back and nothing at all is saved.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass

from django.apps import apps
from django.db import connection
from django.db.models import Max

MONEY = 'money'
HISTORY = 'history'


@dataclass(frozen=True)
class Lock:
    model: str
    what: str
    kind: str = MONEY
    parent: tuple = ()                  # (column, parent model): rows may not be added to an existing parent either
    free: frozenset = frozenset()       # columns that are allowed to change
    once: frozenset = frozenset()       # columns that may be filled in once, while still empty
    moves: frozenset = frozenset()      # (column, from, to) changes that are allowed


def _log(model, what, free=(), once=()):
    return Lock(model, what, HISTORY, free=frozenset(free), once=frozenset(once))


SETTLEMENT = frozenset({'paid_amount', 'balance', 'tds_withheld', 'paid_at'})      # what a new payment moves on an invoice
GETTING_PAID = frozenset(('status', old, new) for old in ('issued', 'partially_paid') for new in ('partially_paid', 'paid'))

LOCKS = [
    Lock('crm.Invoice', 'an existing invoice', free=SETTLEMENT, moves=GETTING_PAID),
    Lock('crm.InvoiceLine', 'an existing invoice', parent=('invoice_id', 'crm.Invoice')),
    Lock('crm.CreditNote', 'an existing credit note'),
    Lock('crm.Payment', 'an existing payment record'),
    Lock('crm.PaymentAllocation', 'an existing payment record', parent=('payment_id', 'crm.Payment')),
    Lock('crm.ReceiptVoucher', 'an existing receipt'),
    Lock('crm.Refund', 'an existing refund'),
    Lock('crm.Dispute', 'an existing payment dispute'),
    Lock('crm.Settlement', 'an existing payment settlement'),
    Lock('crm.TdsReceivable', 'an existing payment tax record'),
    Lock('crm.PaymentAttempt', 'a payment attempt record'),
    Lock('crm.GatewayEvent', 'a payment gateway record'),
    Lock('crm.Expense', 'an existing expense'),
    Lock('crm.ExpenseAllocation', 'an existing expense', parent=('expense_id', 'crm.Expense')),
    Lock('crm.ExpensePayment', 'an existing expense', parent=('expense_id', 'crm.Expense')),
    Lock('crm.RecurringExpense', 'a recurring expense'),
    Lock('crm.TdsChallan', 'a tax payment record'),
    _log('crm.AuditLog', 'the audit log'),
    _log('crm.AuditCheckpoint', 'the audit log'),
    _log('crm.SecurityEvent', 'the security log'),
    _log('crm.ExportLog', 'the export log'),
    _log('crm.DeliveryLog', 'the message log', free=('status', 'attempts', 'error', 'provider_id')),
    _log('crm.JobRun', 'the job log', free=('status', 'attempts', 'started_at', 'finished_at', 'error', 'result', 'resolved_reason')),
    _log('crm.UserSession', 'the sign-in log', free=('last_seen_at',), once=('ended_at',)),
    _log('crm.WorkPeriod', 'the working-time log', free=('last_activity_at',), once=('ended_at', 'end_reason')),
    _log('crm.BreakPeriod', 'the working-time log', once=('ended_at', 'end_reason')),
    _log('crm.TimeEntry', 'the timesheet log', free=('status', 'approved_by_id', 'decided_at', 'reject_comment')),
    _log('crm.LeadActivity', 'the activity history', free=('lead_id',)),            # merging two leads moves history
    _log('crm.StageHistory', 'the stage history', free=('lead_id',)),
    _log('crm.LeadAssignment', 'the assignment history', free=('lead_id', 'undo_until')),
    _log('crm.DeliverableEvent', 'a delivery timeline'),
    _log('crm.WorkEvent', 'a studio timeline'),
    _log('crm.QuotationView', 'the quotation view log'),
    _log('crm.WebinarLeadActivity', 'the registration history'),
    _log('crm.ChatSession', 'website chat history', free=('lead_id', 'lead_captured_at', 'manager_alerted_at')),
    _log('crm.ChatMessage', 'website chat history'),
]
ALWAYS_FREE = frozenset({'updated_at'})          # saving a row without changing anything is not an edit

WRITE = re.compile(r'^\s*(INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?)\s+'
                   r'(?:ONLY\s+)?[`"\[]?(\w+)', re.I)


class Locked(Exception):
    def __init__(self, lock: Lock, detail: str = ''):
        self.lock, self.detail = lock, detail
        super().__init__(lock.what)


class _Watch:
    def __init__(self):
        self.locks = {apps.get_model(lock.model)._meta.db_table: lock for lock in LOCKS}
        self.top: dict[str, int] = {}          # model -> highest id before anything was written to it
        self.before: dict[str, dict] = {}      # table -> its protected rows, copied before the first risky statement
        self.reading = False

    def __call__(self, execute, sql, params, many, context):
        if not self.reading:
            found = WRITE.match(sql)
            lock = self.locks.get(found.group(2)) if found else None
            if lock is not None:
                self.reading = True
                try:
                    self._prepare(found.group(2), lock, found.group(1).upper(), sql)
                finally:
                    self.reading = False
        return execute(sql, params, many, context)

    def _highest(self, label: str) -> int:
        if label not in self.top:
            self.top[label] = apps.get_model(label)._base_manager.aggregate(n=Max('pk'))['n'] or 0
        return self.top[label]

    def _prepare(self, table: str, lock: Lock, verb: str, sql: str):
        self._highest(lock.model)
        if lock.parent:
            self._highest(lock.parent[1])
        adds_only = verb.startswith('INSERT') and 'ON CONFLICT' not in sql.upper() and not lock.parent
        if table not in self.before and not adds_only:
            self.before[table] = self._rows(lock)

    def _rows(self, lock: Lock) -> dict:
        model = apps.get_model(lock.model)
        if lock.parent:
            column, parent = lock.parent
            rows = model._base_manager.filter(**{f'{column}__lte': self._highest(parent)})
        else:
            rows = model._base_manager.filter(pk__lte=self._highest(lock.model))
        key = model._meta.pk.attname
        return {row[key]: row for row in rows.values()}

    def verify(self):
        for table, before in self.before.items():
            lock = self.locks[table]
            after = self._rows(lock)
            if before.keys() != after.keys():
                raise Locked(lock, f'rows added or removed: {sorted(before.keys() ^ after.keys())[:5]}')
            for pk, row in before.items():
                for column, old in row.items():
                    new = after[pk][column]
                    if new == old or column in lock.free or column in ALWAYS_FREE:
                        continue
                    if column in lock.once and old in (None, ''):
                        continue
                    if (column, old, new) in lock.moves:
                        continue
                    raise Locked(lock, f'row {pk}, column {column}')


@contextmanager
def locked_records():
    """Wrap a change in this, inside `transaction.atomic()`. Raises `Locked` if a protected row was touched."""
    watch = _Watch()
    with connection.execute_wrapper(watch):
        yield
    watch.verify()
