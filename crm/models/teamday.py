"""The operations manager's day: the ticks on their daily checklist, and the one combined report a day that goes to the CEO."""
from __future__ import annotations

from django.db import models
from django.utils import timezone

from .base import USER


class ChecklistTick(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='+')
    day = models.DateField(db_index=True)
    item = models.CharField(max_length=12, help_text='The checklist item key (crm.modules.teamday.checklist).')
    ticked_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'day', 'item'], name='crm_checklisttick_unique')]

    def __str__(self):
        return f'{self.user} {self.day} {self.item}'


class TeamDayReport(models.Model):
    """The company's day in one report: built from the sign-offs and the live figures, with the manager's own notes, sent once."""
    day = models.DateField(unique=True)
    author = models.ForeignKey(USER, on_delete=models.PROTECT, related_name='+')
    summary = models.JSONField(default=dict, help_text='The figures, frozen when the report was sent.')
    issues = models.TextField('Unresolved issues', blank=True)
    decisions = models.TextField('Decisions for the CEO', blank=True)
    priorities = models.TextField("Tomorrow's priorities", blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    sent_to = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-day']

    def __str__(self):
        return f'Team report {self.day}'

    @property
    def is_sent(self) -> bool:
        return self.sent_at is not None
