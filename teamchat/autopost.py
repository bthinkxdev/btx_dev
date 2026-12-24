"""Automatic posts from the CRM into chat (Phase 2). Off everywhere until a channel switches one on.

- New leads           -> channels with "New leads" on
- Payments verified   -> channels with "Payments received" on
- Invoices issued     -> channels with "Invoices issued" on
- Task status changes -> the task's own discussion (if anyone has started one), and channels with "Task Centre updates" on
- Deals won, contracts started, new support tickets and expenses waiting for approval -> channels with that feed on
  (taken from the audit log, the same record of events every module already writes)

Each post carries a record link, so people who may not open the record (a designer and a payment, say) only see that one
was shared. A failure here never stops the CRM action that caused it.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

logger = logging.getLogger('teamchat')


def _channels(key):
    from .models import Conversation
    return [c for c in Conversation.objects.filter(kind__in=['channel', 'private'], archived_at__isnull=True)
            if key in (c.auto_posts or [])]


def _post(key, text, meta=None, extra=()):
    from .services import post_auto
    targets = {c.pk: c for c in _channels(key)}
    for c in extra:
        targets[c.pk] = c
    for conv in targets.values():
        try:
            post_auto(conv, text, meta={'event': key, **(meta or {})})
        except Exception:
            logger.exception('Team Chat automatic post failed')


def _later(fn):
    transaction.on_commit(lambda: _safe(fn))


def _safe(fn):
    try:
        fn()
    except Exception:
        logger.exception('Team Chat automatic post failed')


def _token(kind, obj):
    from .registry import KINDS
    k = KINDS[kind]
    return f'#[{k.title(obj)[:150]}]({kind}:{obj.pk})'


@receiver(post_save, sender='crm.Lead', dispatch_uid='teamchat_lead_new')
def lead_created(sender, instance, created, raw=False, **kwargs):
    if raw or not created:
        return
    src = instance.source.name if instance.source_id else 'a source'
    _later(lambda: _post('lead_new', f'🆕 New lead from {src}: {_token("lead", instance)}', {'lead': instance.pk}))


def _remember_status(sender, instance, raw=False, **kwargs):
    if raw or not instance.pk:
        instance._tc_old_status = None
        return
    instance._tc_old_status = sender.objects.filter(pk=instance.pk).values_list('status', flat=True).first()


pre_save.connect(_remember_status, sender='crm.Payment', dispatch_uid='teamchat_payment_pre')
pre_save.connect(_remember_status, sender='crm.Invoice', dispatch_uid='teamchat_invoice_pre')


@receiver(post_save, sender='crm.Payment', dispatch_uid='teamchat_payment')
def payment_saved(sender, instance, created, raw=False, **kwargs):
    from crm.models.payments import P_VERIFIED
    if raw or instance.status != P_VERIFIED or getattr(instance, '_tc_old_status', None) == P_VERIFIED:
        return
    _later(lambda: _post('payment_received', f'💰 Payment received: {_token("payment", instance)}', {'payment': instance.pk}))


@receiver(post_save, sender='crm.Invoice', dispatch_uid='teamchat_invoice')
def invoice_saved(sender, instance, created, raw=False, **kwargs):
    from crm.models.billing import INV_ISSUED
    if raw or instance.status != INV_ISSUED or getattr(instance, '_tc_old_status', None) == INV_ISSUED:
        return
    _later(lambda: _post('invoice_issued', f'🧾 Invoice issued: {_token("invoice", instance)}', {'invoice': instance.pk}))


@receiver(post_save, sender='crm.WorkEvent', dispatch_uid='teamchat_task_event')
def task_event(sender, instance, created, raw=False, **kwargs):
    if raw or not created or instance.kind != 'status' or instance.task_id is None:
        return

    def go():
        from .models import Conversation
        task = instance.task
        extra = list(Conversation.objects.filter(kind='record', record_kind='task', object_id=str(task.pk)))
        _post('task_update', f'{_token("task", task)}: {instance.summary[:300]}', {'task': task.pk}, extra=extra)
    _later(go)


# audit action -> channel feed. The line itself is the record timeline's ("Veena marked the lead won: L-12 Meera").
FEEDS = {'lead.won': 'deal_won', 'contract.activated': 'contract_activated', 'ticket.created': 'ticket_new',
         'expense.submitted': 'expense_submitted'}


@receiver(post_save, sender='crm.AuditLog', dispatch_uid='teamchat_feeds')
def audit_feed(sender, instance, created, raw=False, **kwargs):
    if raw or not created or instance.action not in FEEDS or instance.result != 'success':
        return

    def go():
        from .timeline import line_for
        found = line_for(instance)
        if found is not None:
            _post(FEEDS[instance.action], found[1], {'audit': instance.pk})
    _later(go)
