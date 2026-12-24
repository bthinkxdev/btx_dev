"""End-of-day sign-off: every tracked employee asks their manager to sign off their day before they can sign out.

One `DaySignoff` per person per day holds where the day stands. Each request is a `SignoffRound`: what they wrote, the review data
frozen at that moment, any files, and the decision on it. A returned day gets a new round when they ask again; rounds are never
removed, so the history of a day is complete."""
from __future__ import annotations

import uuid

from django.db import models
from django.utils import timezone

from .base import USER
from .core import private_storage

SIGNOFF_STATES = [('requested', 'Waiting for review'), ('returned', 'Returned'), ('approved', 'Signed off'),
                  ('missed', 'Not signed off')]
DECISIONS = [('approved', 'Approved'), ('returned', 'Returned')]


def signoff_upload_to(instance, filename):
    ext = ('.' + filename.rsplit('.', 1)[1].lower()[:5]) if '.' in filename else ''
    return f'signoff/{timezone.now():%Y/%m}/{uuid.uuid4().hex}{ext}'


class DaySignoff(models.Model):
    user = models.ForeignKey(USER, on_delete=models.PROTECT, related_name='crm_signoffs')
    day = models.DateField(db_index=True)
    status = models.CharField(max_length=10, choices=SIGNOFF_STATES, default='requested', db_index=True)
    reviewer = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+',
                                 help_text='Who the latest request went to: their manager, or the manager above when that one is away.')
    requested_at = models.DateTimeField(null=True, blank=True, help_text='The latest request. An approved day ends at this time.')
    escalated_at = models.DateTimeField(null=True, blank=True, help_text='When a request left waiting was also sent up a level.')
    decided_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-day', '-requested_at']
        constraints = [models.UniqueConstraint(fields=['user', 'day'], name='crm_daysignoff_unique')]

    def __str__(self):
        return f'{self.user} {self.day} {self.status}'

    def latest_round(self):
        return self.rounds.order_by('-seq').first()


class SignoffRound(models.Model):
    signoff = models.ForeignKey(DaySignoff, on_delete=models.CASCADE, related_name='rounds')
    seq = models.PositiveSmallIntegerField()
    requested_at = models.DateTimeField(default=timezone.now)
    note = models.TextField(help_text='What they did, what is pending and what is blocking them, in their words.')
    review = models.JSONField(default=dict, help_text='What the reviewer sees, frozen when the request was made.')
    decision = models.CharField(max_length=10, choices=DECISIONS, blank=True)
    decided_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True, help_text='Why it was returned, or a comment on approval.')

    class Meta:
        ordering = ['seq']
        constraints = [models.UniqueConstraint(fields=['signoff', 'seq'], name='crm_signoffround_unique')]

    def __str__(self):
        return f'{self.signoff} round {self.seq}'


class SignoffFile(models.Model):
    """Evidence attached to a request: a screenshot of a call log, a test report, a finished file."""
    round = models.ForeignKey(SignoffRound, on_delete=models.CASCADE, related_name='files')
    file = models.FileField(upload_to=signoff_upload_to, storage=private_storage, max_length=300)
    original_name = models.CharField(max_length=255)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    uploaded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return self.original_name
