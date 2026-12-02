"""Close Day: the end-of-day gate for sales people, the screenshots they upload as evidence, and the audit trail of both.

The gate only ever looks at a bounded amount of work: the follow-ups due on that day and the leads newly given to the person.
The old backlog is never part of it."""
from __future__ import annotations

import uuid

from django.db import models
from django.utils import timezone

from .base import USER
from .core import private_storage


def evidence_upload_to(instance, filename):
    ext = ('.' + filename.rsplit('.', 1)[1].lower()[:5]) if '.' in filename else ''
    return f'closeday/{timezone.now():%Y/%m}/{uuid.uuid4().hex}{ext}'


class DayClose(models.Model):
    STATUSES = [('closed', 'Closed'), ('forced', 'Closed with items left (soft launch)'),
                ('override', 'Closed by a manager'), ('missed', 'Never closed')]
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='crm_day_closes')
    day = models.DateField(db_index=True)
    status = models.CharField(max_length=10, choices=STATUSES, default='closed')
    mode = models.CharField(max_length=6, default='soft', help_text='Close Day mode when the day was closed.')
    closed_at = models.DateTimeField(default=timezone.now)
    snapshot = models.JSONField(default=dict, help_text='What the gate showed at that moment.')
    override_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    override_reason = models.CharField(max_length=300, blank=True)
    reviewed_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-day']
        constraints = [models.UniqueConstraint(fields=['user', 'day'], name='crm_dayclose_unique')]

    def __str__(self):
        return f'{self.user} {self.day} {self.status}'


class DayEvidence(models.Model):
    """A screenshot of a call log or chat that backs up a follow-up that was moved to another day."""
    STATUSES = [('pending', 'Waiting for review'), ('accepted', 'Accepted'), ('rejected', 'Rejected')]
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='crm_day_evidence')
    day = models.DateField(db_index=True)
    lead = models.ForeignKey('crm.Lead', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    kind = models.CharField(max_length=10, choices=[('call', 'Call log'), ('chat', 'Chat')], default='call')
    image = models.FileField(upload_to=evidence_upload_to, storage=private_storage, max_length=300)
    original_name = models.CharField(max_length=255)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64, db_index=True)
    note = models.CharField(max_length=300, blank=True)
    uploaded_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=10, choices=STATUSES, default='pending')
    reviewed_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['-uploaded_at']
        indexes = [models.Index(fields=['user', 'day'])]

    def __str__(self):
        return f'{self.user} {self.day} {self.original_name}'
