"""Operational exceptions: a thing the business must fix, raised the moment it is found and kept visible until it is resolved.

A nightly check that only prints a line is easy to miss. An exception is a record with an owner, a severity and a state, so a missing
delivery plan, an overlapping invoice or an overdue retainer stays in front of the right person until the condition clears."""
from __future__ import annotations

from django.db import models
from django.db.models import Q
from django.utils import timezone

from .base import USER, TimeStamped

EXCEPTION_KINDS = [
    ('missing_plan', 'No delivery plan'), ('empty_plan', 'Delivery plan has nothing to deliver'),
    ('billing_overlap', 'Overlapping billing'), ('billing_failed', 'Recurring invoice failed'),
    ('retainer_overdue', 'Retainer invoice overdue'), ('retainer_hold', 'Retainer hold needs a decision'),
    ('retainer_resume', 'Retainer is paid up and can resume'), ('amend_mismatch', 'Amendment needs reconciling'),
    ('work_late', 'Client work is late'), ('work_unassigned', 'Client work nobody has taken'), ('work_client_silent', 'Client has not answered'),
    ('work_extra_open', 'Outside-package decision waiting'), ('ad_unattended', 'Live ad nobody is checking'),
    ('work_question_open', 'Question nobody has answered'), ('work_production', 'Approved work waiting for production files'),
    ('work_undelivered', 'Finished work not delivered'),
]
WORK_EXCEPTIONS = ('work_late', 'work_unassigned', 'work_client_silent', 'work_extra_open', 'ad_unattended', 'work_question_open',
                   'work_production', 'work_undelivered')
EXCEPTION_SEVERITIES = [('info', 'For information'), ('warning', 'Needs attention'), ('critical', 'Critical')]


class OperationalException(TimeStamped):
    kind = models.CharField(max_length=24, choices=EXCEPTION_KINDS, db_index=True)
    key = models.CharField(max_length=120, help_text='One open exception per key, so the same problem is never listed twice.')
    severity = models.CharField(max_length=10, choices=EXCEPTION_SEVERITIES, default='warning', db_index=True)
    title = models.CharField(max_length=200)
    detail = models.TextField(blank=True)
    client = models.ForeignKey('crm.Client', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    contract = models.ForeignKey('crm.Contract', null=True, blank=True, on_delete=models.PROTECT, related_name='exceptions')
    owner = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    status = models.CharField(max_length=10, default='open', db_index=True,
                              choices=[('open', 'Open'), ('resolved', 'Resolved'), ('dismissed', 'Dismissed')])
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    resolution = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['key'], condition=Q(status='open'), name='crm_exception_one_open_per_key')]

    def __str__(self):
        return self.title

    @property
    def age_days(self) -> int:
        return (timezone.now() - self.created_at).days
