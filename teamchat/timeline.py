"""A record's discussion is also its timeline: what happens to the record shows up where the team talks about it.

Every business action is already written to the audit log. When a milestone is logged (an invoice issued, a payment
verified, a lead won, a ticket closed and so on) and somebody has started a discussion on that record, a short line is
posted there. If the record belongs to a customer who has a discussion too, the line is also posted there, so the
customer's discussion reads as their whole story.

Nothing is posted where nobody has talked yet, so chat never fills with records no one is following. HR records are left
out on purpose: an employee's discussion is open to everyone, their HR history is not. A failure here never touches the
action that caused it.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

logger = logging.getLogger('teamchat')

# audit action -> (record kind in the registry, what happened). Only milestones: edits and views are not news.
MILESTONES = {
    'lead.won': ('lead', 'marked the lead won'),
    'lead.lost': ('lead', 'marked the lead lost'),
    'lead.reopened': ('lead', 'reopened the lead'),
    'lead.reassigned': ('lead', 'gave the lead to someone else'),
    'lead.stage_changed': ('lead', 'moved the lead'),
    'lead.client_linked': ('lead', 'linked the lead to a customer'),
    'client.status_changed': ('client', 'changed the customer status'),
    'quotation.sent': ('quotation', 'sent the quotation'),
    'quotation.approved': ('quotation', 'approved the quotation'),
    'quotation.accepted': ('quotation', 'recorded the quotation as accepted'),
    'quotation.rejected': ('quotation', 'recorded the quotation as declined'),
    'quotation.converted': ('quotation', 'turned the quotation into work'),
    'contract.activated': ('contract', 'activated the contract'),
    'contract.suspended': ('contract', 'paused the contract'),
    'contract.resumed': ('contract', 'resumed the contract'),
    'contract.renewed': ('contract', 'renewed the contract'),
    'contract.renewal_lost': ('contract', 'recorded that the contract will not renew'),
    'contract.terminated': ('contract', 'ended the contract'),
    'contract.completed': ('contract', 'completed the contract'),
    'contract.expired': ('contract', 'saw the contract expire'),
    'invoice.issued': ('invoice', 'issued the invoice'),
    'invoice.sent': ('invoice', 'sent the invoice'),
    'invoice.reminder_sent': ('invoice', 'sent a payment reminder'),
    'invoice.promise_to_pay': ('invoice', 'noted a promise to pay'),
    'invoice.disputed': ('invoice', 'marked the invoice as disputed'),
    'invoice.cancelled': ('invoice', 'cancelled the invoice'),
    'invoice.written_off': ('invoice', 'wrote off the invoice'),
    'payment.recorded': ('payment', 'recorded a payment'),
    'payment.verified': ('payment', 'verified the payment'),
    'payment.rejected': ('payment', 'rejected the payment'),
    'payment.disputed': ('payment', 'marked the payment as disputed'),
    'project.created': ('project', 'started the project'),
    'project.status': ('project', 'changed the project status'),
    'project.closed': ('project', 'closed the project'),
    'ticket.created': ('ticket', 'opened the ticket'),
    'ticket.assigned': ('ticket', 'assigned the ticket'),
    'ticket.status': ('ticket', 'changed the ticket status'),
    'expense.submitted': ('expense', 'submitted the expense'),
    'expense.approved': ('expense', 'approved the expense'),
    'expense.correction_requested': ('expense', 'asked for a correction'),
    'expense.paid': ('expense', 'paid the expense'),
    'expense.reversed': ('expense', 'reversed the expense'),
}


def _to_text(obj, changes) -> str:
    """'to Qualified' when the change names a new stage or status, using the record's own labels."""
    if not isinstance(changes, dict):
        return ''
    for field in ('stage', 'status'):
        val = changes.get(field)
        if isinstance(val, (list, tuple)) and len(val) == 2:
            new = val[1]
            break
    else:
        new = changes.get('to')
        field = 'status'
    if not new:
        return ''
    try:
        choices = dict(obj._meta.get_field(field).choices or [])
    except Exception:
        choices = {}
    return f' to {choices.get(new, str(new).replace("_", " "))}'


def line_for(row):
    """(record, text) for an audit row that is a milestone, else None."""
    from .registry import KINDS
    entry = MILESTONES.get(row.action)
    if entry is None:
        return None
    kind = KINDS.get(entry[0])
    obj = kind.get(row.object_id) if kind else None
    if obj is None:
        return None
    who = row.actor_name or ('The system' if row.actor_type in ('system', 'job') else 'The customer' if row.actor_type == 'customer' else 'Someone')
    token = f'#[{kind.title(obj)[:150]}]({kind.key}:{obj.pk})'
    return obj, f'{who} {entry[1]}{_to_text(obj, row.changes)}: {token}'


def post(row) -> int:
    """Post the line into the record's discussion and its customer's. Returns how many discussions got it."""
    from .models import KIND_RECORD, Conversation
    from .services import post_auto
    found = line_for(row)
    if found is None:
        return 0
    obj, text = found
    kind_key = MILESTONES[row.action][0]
    targets = [(kind_key, obj.pk)]
    client_id = getattr(obj, 'client_id', None)
    if client_id and kind_key != 'client':
        targets.append(('client', client_id))
    sent = 0
    for key, pk in targets:
        conv = Conversation.objects.filter(kind=KIND_RECORD, record_kind=key, object_id=str(pk), archived_at__isnull=True).first()
        if conv is not None:
            post_auto(conv, text, meta={'event': row.action, 'record': f'{kind_key}:{obj.pk}'})
            sent += 1
    return sent


@receiver(post_save, sender='crm.AuditLog', dispatch_uid='teamchat_record_timeline')
def audit_written(sender, instance, created, raw=False, **kwargs):
    if raw or not created or instance.action not in MILESTONES or instance.result != 'success':
        return

    def go():
        try:
            post(instance)
        except Exception:
            logger.exception('Team Chat record timeline post failed')
    transaction.on_commit(go)
