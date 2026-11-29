"""Retainer stability: what is billed, what is paid, what overlaps, and what to do when a retainer is not being paid.

The contract says what was sold, billing says what must be invoiced, delivery says what must be done. This module keeps the
first two honest against each other: no period is billed twice, every line shows whether its invoice is paid, an amendment is
reconciled before it starts, and unpaid retainers are warned, noticed and held only by a decision and after a grace period."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Q, Sum
from django.urls import reverse

from crm.core import approvals, audit, india, notify, ops
from crm.core.money import ZERO, q2
from crm.models import BillingSchedule, CompanySettings, Contract, Invoice, PaymentAllocation
from crm.models.billing import INV_DRAFT, INV_OPEN, INV_PAID, INV_PENDING, INV_POSTED
from crm.models.catalog import RECURRING_MODELS

BILLED = ('generated', 'sent')                       # a row that already has an invoice


def contract_url(c) -> str:
    return reverse('crm:contract_detail', args=[c.pk])


def _recurring_lines(c):
    return c.lines.filter(billing_model__in=list(RECURRING_MODELS))


def _invoice_of(row):
    try:
        return row.invoice
    except Exception:
        return None


def _fmt(d: date) -> str:
    return f'{d:%d %b %Y}'


# ================================================================ amendments never bill the same days twice

def amendment_conflicts(old: Contract, effective_from: date) -> list[dict]:
    """Invoiced billing periods that run on or past the effective date. The new version bills from that date, so every such day
    would be billed twice. The date must come after the last invoiced day."""
    out = []
    for ln in _recurring_lines(old):
        rows = list(BillingSchedule.objects.filter(contract_line=ln, status__in=BILLED, period_end__gte=effective_from)
                    .select_related('contract_line').order_by('period_start'))
        if not rows:
            continue
        safe = max(r.period_end for r in rows) + timedelta(days=1)
        for row in rows:
            out.append({'line': ln, 'row': row, 'invoice': _invoice_of(row), 'safe_date': safe})
    return out


def safe_dates(old: Contract, effective_from: date, limit: int = 3) -> list[date]:
    """The next dates an amendment can start on: after every invoiced day, and on a billing boundary so no period is cut."""
    from django.db.models import Max
    dates = set()
    for ln in _recurring_lines(old):
        last = BillingSchedule.objects.filter(contract_line=ln, status__in=BILLED).aggregate(m=Max('period_end'))['m']
        floor = max(effective_from, last + timedelta(days=1)) if last else effective_from
        row = (BillingSchedule.objects.filter(contract_line=ln, period_end__gte=floor).exclude(status='skipped')
               .order_by('period_start').first())
        dates.add((row.period_start if row.period_start >= floor else row.period_end + timedelta(days=1)) if row else floor)
    return sorted(dates)[:limit]


def conflict_message(conflicts: list[dict], old: Contract, effective_from: date) -> str:
    c = conflicts[0]
    row, inv = c['row'], c['invoice']
    which = f' (invoice {inv.display_number})' if inv is not None else ''
    suggested = ', '.join(_fmt(d) for d in safe_dates(old, effective_from)) or _fmt(c['safe_date'])
    more = f' and {len(conflicts) - 1} more' if len(conflicts) > 1 else ''
    return (f'"{c["line"].description}" is already invoiced for {_fmt(row.period_start)} to {_fmt(row.period_end)}{which}{more}. '
            f'A new version cannot start inside an invoiced period, because those days would be billed twice. '
            f'Choose {suggested} or later, or issue a credit note for that period first.')


def trim_straddling_rows(old: Contract, effective_from: date, actor=None) -> int:
    """A not-yet-invoiced period that straddles the effective date ends the day before it, with its amount pro-rated by days.
    The new version then bills from the effective date, so there is no gap and no overlap."""
    n = 0
    rows = BillingSchedule.objects.filter(contract_line__contract=old, status='scheduled', period_start__lt=effective_from,
                                          period_end__gte=effective_from)
    for row in rows:
        whole = (row.period_end - row.period_start).days + 1
        used = (effective_from - row.period_start).days
        if used <= 0 or whole <= 0:
            continue
        amount = q2(row.amount * Decimal(used) / Decimal(whole))
        BillingSchedule.objects.filter(pk=row.pk).update(period_end=effective_from - timedelta(days=1), amount=amount)
        audit.log('contract.period_trimmed', old, actor=actor, changes={'row': row.pk, 'period_end': [row.period_end, effective_from - timedelta(days=1)],
                                                                         'amount': [str(row.amount), str(amount)]})
        n += 1
    return n


def amendment_blockers(new: Contract) -> list[str]:
    """Reasons a draft amendment cannot be activated yet. Checked again at activation, because invoices may have been created since."""
    if not new.previous_id:
        return []
    eff = new.effective_from or new.start_date
    conflicts = amendment_conflicts(new.previous, eff)
    return [conflict_message(conflicts, new.previous, eff)] if conflicts else []


def overlap_with_invoiced(row: BillingSchedule) -> BillingSchedule | None:
    """Another invoiced period of the same service on the same contract (any version) that shares days with this one."""
    ln = row.contract_line
    c = ln.contract
    if not c.number:
        return None
    qs = (BillingSchedule.objects.filter(contract_line__contract__client_id=c.client_id, contract_line__contract__number=c.number,
                                         contract_line__description=ln.description, status__in=BILLED)
          .exclude(pk=row.pk).filter(period_start__lte=row.period_end, period_end__gte=row.period_start))
    if ln.service_id:
        qs = qs.filter(contract_line__service_id=ln.service_id)
    return qs.select_related('contract_line__contract').first()


def find_overlaps() -> list[tuple[BillingSchedule, BillingSchedule]]:
    """Every pair of invoiced periods, for the same service on one contract, that share days. There should never be any."""
    groups: dict = {}
    rows = (BillingSchedule.objects.filter(status__in=BILLED)
            .select_related('contract_line__contract').order_by('contract_line__contract__number', 'period_start'))
    for r in rows:
        ln = r.contract_line
        c = ln.contract
        groups.setdefault((c.client_id, c.number, ln.service_id, ln.description), []).append(r)
    pairs = []
    for items in groups.values():
        items.sort(key=lambda r: r.period_start)
        for a, b in zip(items, items[1:]):
            if b.period_start <= a.period_end:
                pairs.append((a, b))
    return pairs


def amendment_preview(new: Contract) -> dict | None:
    """What activating a draft amendment will do to billing and to delivery, shown before anyone presses Activate."""
    if not new.previous_id:
        return None
    from crm.models import Deliverable
    old = new.previous
    eff = new.effective_from or new.start_date
    scheduled = BillingSchedule.objects.filter(contract_line__contract=old, status='scheduled').select_related('contract_line')
    trim = [r for r in scheduled if r.period_start < eff <= r.period_end]
    skip = [r for r in scheduled if r.period_start >= eff]
    kept = BillingSchedule.objects.filter(contract_line__contract=old, status__in=BILLED).count()
    old_lines = {(ln.service_id, ln.description): ln for ln in old.lines.all()}
    new_lines = {(ln.service_id, ln.description): ln for ln in new.lines.all()}
    changes = []
    for key, ln in new_lines.items():
        was = old_lines.get(key)
        if was is None:
            changes.append(f'Added: {ln.description} at {ln.unit_price}')
        elif was.unit_price != ln.unit_price or was.quantity != ln.quantity:
            changes.append(f'Changed: {ln.description} from {was.quantity} x {was.unit_price} to {ln.quantity} x {ln.unit_price}')
    for key, ln in old_lines.items():
        if key not in new_lines:
            changes.append(f'Removed: {ln.description}')
    stays = cancels = 0
    plan = getattr(old, 'delivery_plan', None)
    if plan is not None:
        for d in plan.deliverables.filter(due_date__gte=eff).exclude(status__in=['cancelled', 'skipped', 'delivered']):
            if d.status == 'upcoming' and not d.locked and d.quantity_done == 0:
                cancels += 1
            else:
                stays += 1
    return {'old': old, 'effective': eff, 'trim': trim, 'skip': skip, 'skip_total': sum((r.amount for r in skip), ZERO), 'kept': kept,
            'blocked': amendment_blockers(new), 'changes': changes, 'deliverables_cancelled': cancels, 'deliverables_stay': stays,
            'safe_dates': safe_dates(old, eff)}


# ================================================================ is each retainer line paid?

def payment_state(row: BillingSchedule, today: date | None = None) -> dict:
    """One word for where a billing period stands, with the invoice and what is owed."""
    today = today or india.today()
    if row.status == 'skipped':
        return {'key': 'skipped', 'label': 'Skipped', 'tone': 'grey', 'invoice': None, 'balance': ZERO, 'days_overdue': 0}
    if row.status == 'failed':
        return {'key': 'failed', 'label': 'Invoice failed', 'tone': 'red', 'invoice': None, 'balance': ZERO, 'days_overdue': 0}
    if row.status == 'scheduled':
        due = row.invoice_date <= today
        return {'key': 'to_bill' if due else 'not_billed', 'label': 'To be billed' if due else 'Not billed yet',
                'tone': 'amber' if due else 'grey', 'invoice': None, 'balance': ZERO, 'days_overdue': 0}
    inv = _invoice_of(row)
    if inv is None:
        return {'key': 'no_invoice', 'label': 'Invoice missing', 'tone': 'red', 'invoice': None, 'balance': ZERO, 'days_overdue': 0}
    base = {'invoice': inv, 'balance': inv.balance, 'days_overdue': 0}
    if inv.status in (INV_DRAFT, INV_PENDING):
        return {**base, 'key': 'draft', 'label': 'Invoice not issued', 'tone': 'amber'}
    if inv.status == INV_PAID:
        return {**base, 'key': 'paid', 'label': 'Paid', 'tone': 'green'}
    if inv.status in INV_OPEN and inv.balance > 0:
        if inv.due_date < today:
            days = (today - inv.due_date).days
            return {**base, 'key': 'overdue', 'label': f'Overdue {days} day{"s" if days != 1 else ""}', 'tone': 'red', 'days_overdue': days}
        part = inv.balance < inv.grand_total
        return {**base, 'key': 'partial' if part else 'unpaid', 'label': 'Part paid' if part else f'Due {_fmt(inv.due_date)}', 'tone': 'blue'}
    return {**base, 'key': inv.status, 'label': inv.get_status_display(), 'tone': 'grey'}


def line_status(c: Contract, today: date | None = None) -> list[dict]:
    """For each recurring line: this period's invoice and payment, how far paid up, and anything overdue."""
    today = today or india.today()
    out = []
    rows = list(BillingSchedule.objects.filter(contract_line__contract=c).select_related('contract_line', 'invoice').order_by('period_start'))
    for ln in c.lines.all():
        mine = [r for r in rows if r.contract_line_id == ln.pk]
        states = [(r, payment_state(r, today)) for r in mine]
        current = next(((r, s) for r, s in states if r.period_start <= today <= r.period_end and r.status != 'skipped'), None)
        paid = [r.period_end for r, s in states if s['key'] == 'paid']
        overdue = [s for r, s in states if s['key'] == 'overdue']
        nxt = next((r for r in mine if r.status == 'scheduled' and r.period_start > today), None)
        owed = sum((s['balance'] for r, s in states if s['key'] in ('overdue', 'unpaid', 'partial')), ZERO)
        if overdue:
            overall = 'overdue'
        elif current and current[1]['key'] in ('unpaid', 'partial', 'draft', 'to_bill'):
            overall = 'unpaid'
        elif current and current[1]['key'] == 'paid':
            overall = 'paid_up'
        else:
            overall = 'not_billed'
        out.append({'line': ln, 'current': current, 'paid_through': max(paid) if paid else None, 'next_invoice': nxt,
                    'overdue_amount': sum((s['balance'] for s in overdue), ZERO), 'overdue_days': max((s['days_overdue'] for s in overdue), default=0),
                    'owed': owed, 'overall': overall, 'recurring': ln.billing_model in RECURRING_MODELS})
    return out


def billing_periods_in(client, month: date) -> list[dict]:
    """The billing periods that touch a delivery month, with what each one is invoiced and paid, so a client report shows both calendars."""
    end = india.add_months(month, 1) - timedelta(days=1)
    rows = (BillingSchedule.objects.filter(contract_line__contract__client=client, period_start__lte=end, period_end__gte=month,
                                           contract_line__billing_model__in=list(RECURRING_MODELS))
            .exclude(status='skipped').select_related('contract_line', 'invoice').order_by('period_start'))
    return [{'line': r.contract_line.description, 'start': r.period_start, 'end': r.period_end, 'row': r, 'invoice': _invoice_of(r),
             'state': payment_state(r)} for r in rows]


def with_payment(rows, today: date | None = None):
    """Attach `.pay` (the payment state) to each schedule row for display."""
    today = today or india.today()
    rows = list(rows)
    for r in rows:
        r.pay = payment_state(r, today)
    return rows


# ================================================================ overdue retainers

def overdue_invoices(today: date | None = None, *, contract: Contract | None = None, policy: bool = False):
    """Open recurring invoices past their due date. For the hold policy, disputed invoices and ones with a promise to pay still in the
    future do not count: the client has a reason, and a person already knows."""
    today = today or india.today()
    qs = Invoice.objects.filter(billing_schedule__isnull=False, status__in=INV_OPEN, balance__gt=0, due_date__lt=today)
    if contract is not None:
        qs = qs.filter(contract=contract)
    if policy:
        qs = qs.filter(disputed=False).exclude(promise_date__gte=today).exclude(client__dunning_paused=True)
    return qs.select_related('client', 'contract')


def contract_overdue(c: Contract, today: date | None = None, *, policy: bool = False) -> dict:
    today = today or india.today()
    invs = list(overdue_invoices(today, contract=c, policy=policy).order_by('due_date'))
    return {'invoices': invs, 'total': sum((i.balance for i in invs), ZERO), 'max_days': max(((today - i.due_date).days for i in invs), default=0),
            'oldest': invs[0] if invs else None}


def recurring_metrics(today: date | None = None) -> dict:
    """Contracted value, billed value, cash collected and what is at risk. Unpaid invoices are never counted as collected."""
    from .services import mrr
    today = today or india.today()
    start = india.month_start(today)
    end = india.add_months(start, 1) - timedelta(days=1)
    s = CompanySettings.get()
    invoiced = Invoice.objects.filter(billing_schedule__isnull=False, status__in=INV_POSTED, invoice_date__range=(start, end)) \
        .aggregate(v=Sum('taxable_total'))['v'] or ZERO
    collected = PaymentAllocation.objects.filter(invoice__billing_schedule__isnull=False, reversed_at__isnull=True,
                                                 payment__status__in=['verified', 'partially_refunded'],
                                                 payment__payment_date__range=(start, end)).aggregate(v=Sum('amount'))['v'] or ZERO
    over = list(overdue_invoices(today))
    overdue_balance = sum((i.balance for i in over), ZERO)
    risky = {i.contract_id for i in over if i.contract_id and (today - i.due_date).days >= max(1, s.retainer_warn_after_days)}
    at_risk = ZERO
    for c in Contract.objects.filter(pk__in=risky, status='active').prefetch_related('lines'):
        at_risk += sum((ln.monthly_value for ln in c.lines.all()), ZERO)
    total = mrr(today)
    return {'mrr': total, 'invoiced': invoiced, 'collected': collected, 'overdue_balance': overdue_balance, 'overdue_count': len(over),
            'overdue_contracts': len({i.contract_id for i in over if i.contract_id}), 'mrr_at_risk': at_risk,
            'at_risk_percent': int(at_risk * 100 / total) if total else 0, 'month': start}


# ================================================================ not paying: warn, give notice, hold on a decision

def _claim(c: Contract, level: int) -> bool:
    """Take a step once. Two overlapping runs, or a run that repeats, can never take it twice."""
    return bool(Contract.objects.filter(pk=c.pk, overdue_notice_level__lt=level).update(overdue_notice_level=level))


def _client_email(c: Contract) -> str:
    cl = c.client
    return (cl.billing_contact.email if cl.billing_contact and cl.billing_contact.email else cl.email) or ''


def _hold_date(info: dict, hold_after: int) -> date:
    return info['oldest'].due_date + timedelta(days=hold_after)


def overdue_policy(today: date | None = None) -> int:
    """Daily. Warn, then tell the client a hold is coming, then ask for a decision (or hold, if the company chose that).
    Never holds without a grace period, never holds a disputed or promised invoice, and never holds a contract marked exempt."""
    today = today or india.today()
    s = CompanySettings.get()
    warn, hold, notice = s.retainer_warn_after_days, s.retainer_hold_after_days, s.retainer_hold_notice_days
    acted = 0
    overdue_keys, hold_keys, resume_keys = set(), set(), set()
    for c in Contract.objects.filter(status__in=('active', 'suspended')).select_related('client', 'owner'):
        info = contract_overdue(c, today, policy=True)
        anything = bool(overdue_invoices(today, contract=c).exists())
        if c.status == 'suspended':
            if c.suspended_by_policy and not anything:
                key = f'retainer-resume:{c.pk}'
                resume_keys.add(key)
                _, created = ops.raise_open('retainer_resume', key, title=f'{c.client.display_name} has paid. Resume the retainer?',
                                            detail=f'Contract {c.number} was put on hold for unpaid invoices. Nothing is overdue now.', client=c.client,
                                            contract=c, owner=c.owner, severity='warning', url=contract_url(c))
                acted += 1 if created else 0
            continue
        if not info['invoices']:
            if c.overdue_notice_level:
                Contract.objects.filter(pk=c.pk).update(overdue_notice_level=0)
            continue
        days, total = info['max_days'], info['total']
        manager = notify.manager_of(c.owner) or c.owner
        if warn and days >= warn:
            key = f'retainer-overdue:{c.pk}'
            overdue_keys.add(key)
            ops.raise_open('retainer_overdue', key, title=f'{c.client.display_name}: retainer overdue {days} days', client=c.client, contract=c,
                           owner=c.owner, severity='warning', url=contract_url(c),
                           detail=f'{len(info["invoices"])} invoice(s), {total} unpaid. The oldest was due {_fmt(info["oldest"].due_date)}.')
            if _claim(c, 1):
                acted += 1
            notify.notify([c.owner, manager], f'Retainer overdue: {c.client.display_name}', body=f'{total} unpaid, {days} days late.',
                          url=contract_url(c), event_type='retainer_overdue', level='warning', email=True,
                          dedupe_key=f'retainer-overdue:{c.pk}:{today:%G%V}')
        if not hold or c.hold_exempt:
            continue
        when = _hold_date(info, hold)
        if days >= max(0, hold - notice) and days < hold and _claim(c, 2):
            to = _client_email(c)
            if to:
                notify.send_email(to, f'Notice: service for {c.title} will be put on hold on {_fmt(when)}',
                                  f'Dear {c.client.legal_name},\n\nInvoice {info["oldest"].display_number} for {c.title} is {days} days overdue '
                                  f'({total} outstanding). Unless it is paid or we hear from you, we will have to put your service on hold '
                                  f'from {_fmt(when)}.\n\nPlease contact us if there is a problem with the invoice.\n\nRegards,\n'
                                  f'{CompanySettings.get().legal_name}', obj=c, template_code='retainer_hold_notice')
            notify.notify([c.owner, manager], f'Hold notice sent to {c.client.display_name}', body=f'Service will be held from {_fmt(when)} unless paid.',
                          url=contract_url(c), event_type='retainer_hold_notice', level='warning', dedupe_key=f'retainer-notice:{c.pk}:{info["oldest"].pk}')
            acted += 1
        if days >= hold and _claim(c, 3):
            reason = f'Unpaid retainer: {total} overdue, oldest {days} days late (invoice {info["oldest"].display_number}).'
            hold_keys.add(f'retainer-hold:{c.pk}')
            if s.retainer_hold_mode == 'automatic':
                from .services import suspend
                suspend(c, None, reason, by_policy=True)
                notify.notify([c.owner, manager], f'Retainer put on hold: {c.client.display_name}', body=reason, url=contract_url(c),
                              event_type='retainer_hold', level='critical', email=True, dedupe_key=f'retainer-held:{c.pk}:{today:%Y%m%d}')
            else:
                try:
                    approvals.submit('contract_hold', c, title=f'Hold service for {c.client.display_name}: retainer unpaid', module='contracts',
                                     requested_by=c.owner, level='manager', amount=total, reasons=[reason], message=reason)
                except approvals.ApprovalError:
                    pass
                ops.raise_open('retainer_hold', f'retainer-hold:{c.pk}', title=f'Decide: hold service for {c.client.display_name}?',
                               detail=reason + ' A manager must approve or reject the hold.', client=c.client, contract=c, owner=c.owner,
                               severity='critical', url=contract_url(c))
            acted += 1
        elif days >= hold:
            hold_keys.add(f'retainer-hold:{c.pk}')
    ops.reconcile('retainer_overdue', overdue_keys, 'Nothing is overdue on this retainer any more.')
    ops.reconcile('retainer_hold', hold_keys, 'The hold decision is no longer needed.')
    ops.reconcile('retainer_resume', resume_keys, 'The retainer is active again.')
    return acted


# ================================================================ keep the exceptions list true every night

def reconcile_exceptions() -> int:
    """Raise what is wrong and close what is fixed: a missing delivery plan, an empty one, a failed invoice, an overlapping bill."""
    from crm.models.catalog import RECURRING_MODELS as RM
    opened = 0
    missing, empty, failed, overlaps = set(), set(), set(), set()
    for c in Contract.objects.filter(status='active').select_related('client', 'owner').prefetch_related('lines'):
        if not any(ln.billing_model in RM for ln in c.lines.all()):
            continue
        plan = getattr(c, 'delivery_plan', None)
        if plan is None:
            key = f'missing-plan:{c.pk}'
            missing.add(key)
            _, made = ops.raise_open('missing_plan', key, title=f'No delivery plan for {c.client.display_name}', client=c.client, contract=c,
                                     owner=c.owner, severity='warning', url=contract_url(c),
                                     detail=f'Contract {c.number} is active and billing, but nothing is scheduled to be delivered. Create the plan.')
            opened += int(made)
        elif plan.status == 'active' and not plan.items.filter(is_removed=False, is_paused=False).exists():
            key = f'empty-plan:{c.pk}'
            empty.add(key)
            _, made = ops.raise_open('empty_plan', key, title=f'The delivery plan for {c.client.display_name} has nothing switched on', client=c.client,
                                     contract=c, owner=c.owner, severity='warning', url=contract_url(c),
                                     detail='Every item is removed or paused, so no monthly work will be created. Choose the days for the items.')
            opened += int(made)
    for row in BillingSchedule.objects.filter(status='failed').select_related('contract_line__contract__client', 'contract_line__contract__owner'):
        c = row.contract_line.contract
        key = f'billing-failed:{row.pk}'
        failed.add(key)
        _, made = ops.raise_open('billing_failed', key, title=f'Recurring invoice failed for {c.client.display_name}', client=c.client, contract=c, owner=c.owner,
                                 severity='critical', url=contract_url(c), detail=(row.error or 'The invoice could not be created.')[:300])
        opened += int(made)
    for a, b in find_overlaps():
        c = b.contract_line.contract
        key = f'billing-overlap:{a.pk}:{b.pk}'
        overlaps.add(key)
        _, made = ops.raise_open('billing_overlap', key, title=f'Overlapping invoices for {c.client.display_name}', client=c.client, contract=c, owner=c.owner,
                                 severity='critical', url=contract_url(c),
                                 detail=f'{b.contract_line.description}: {_fmt(a.period_start)} to {_fmt(a.period_end)} and {_fmt(b.period_start)} to '
                                        f'{_fmt(b.period_end)} are both invoiced. Credit one of them.')
        opened += int(made)
    ops.reconcile('missing_plan', missing, 'A delivery plan exists now.')
    ops.reconcile('empty_plan', empty, 'The plan has items switched on.')
    ops.reconcile('billing_failed', failed, 'The invoice was created.')
    ops.reconcile('billing_overlap', overlaps, 'The overlap was corrected.')
    return opened
