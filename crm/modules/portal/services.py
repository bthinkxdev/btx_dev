"""A customer's own account: what they owe, their invoices, the payments we received, their contracts and this month's plan.

Read-only. Everything is limited to the client records the login is linked to (ClientAccess), and drafts are never shown.
"""
from __future__ import annotations

from django.db.models import Sum

from crm.core.money import ZERO
from crm.models import ClientAccess, Contract, Invoice, Payment
from crm.models.billing import INV_OPEN, INV_POSTED
from crm.models.payments import P_COUNTED, P_PENDING, P_REVIEW

SHOWN_CONTRACTS = ('active', 'suspended', 'expired', 'completed')


def clients_of(user):
    """The client records this login may see. Usually one."""
    return [a.client for a in ClientAccess.objects.select_related('client').filter(user=user, client__archived_at__isnull=True)]


def invoices(clients):
    return Invoice.objects.filter(client__in=clients, status__in=INV_POSTED).select_related('client').order_by('-invoice_date', '-pk')


def get_invoice(user, pk):
    """An issued invoice of one of this login's clients, or None."""
    return invoices(clients_of(user)).filter(pk=pk).first()


def invoice_detail(user, pk) -> dict | None:
    """One issued invoice with its items and the payments against it, or None if it is not this login's."""
    inv = get_invoice(user, pk)
    if inv is None:
        return None
    allocs = list(inv.allocations.filter(reversed_at__isnull=True).select_related('payment')
                  .order_by('payment__payment_date', 'payment__pk'))
    return {
        'invoice': inv,
        'lines': list(inv.lines.all()),
        'receipts': [a for a in allocs if a.payment.status in P_COUNTED],  # a payment still being checked has no allocation yet
        'checking': list(inv.direct_payments.filter(status__in=(P_PENDING, P_REVIEW)).order_by('payment_date', 'pk')),
        'multi_client': len(clients_of(user)) > 1,
    }


def amount_due(user):
    """What this login's clients still have to pay on issued invoices."""
    return (invoices(clients_of(user)).filter(status__in=INV_OPEN, balance__gt=0).aggregate(t=Sum('balance'))['t'] or ZERO)


def get_receipt(user, pk):
    """A verified payment of one of this login's clients, or None: a receipt exists only once we have checked the money."""
    return Payment.objects.filter(client__in=clients_of(user), status__in=P_COUNTED, pk=pk).first()


def account(user) -> dict:
    from crm.modules.studio import services as studio
    clients = clients_of(user)
    inv = invoices(clients)
    open_inv = inv.filter(status__in=INV_OPEN, balance__gt=0)
    overdue = [i for i in open_inv if i.is_overdue]
    payments = (Payment.objects.filter(client__in=clients, status__in=P_COUNTED).select_related('client')
                .prefetch_related('allocations__invoice').order_by('-payment_date', '-pk'))
    checking = (Payment.objects.filter(client__in=clients, status__in=(P_PENDING, P_REVIEW)).select_related('client')
                .order_by('-payment_date', '-pk'))
    contracts = (Contract.objects.filter(client__in=clients, status__in=SHOWN_CONTRACTS).select_related('client')
                 .order_by('-start_date', '-pk'))
    return {
        'clients': clients,
        'due': open_inv.aggregate(t=Sum('balance'))['t'] or ZERO,
        'overdue': sum((i.balance for i in overdue), ZERO),
        'overdue_count': len(overdue),
        'invoices': list(inv[:50]),
        'payments': list(payments[:50]),
        'checking': list(checking[:20]),
        'paid_total': payments.aggregate(t=Sum('amount'))['t'] or ZERO,
        'contracts': list(contracts[:20]),
        'plan': [row for c in clients for row in studio.plan_month(c)],
    }
