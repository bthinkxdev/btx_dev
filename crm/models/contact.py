"""Clicks on the CRM Call and WhatsApp buttons.

A click only shows intent, so it is kept apart from the logged activity that should follow it."""
from __future__ import annotations

from django.db import models
from django.utils import timezone

from .base import USER


class ContactIntent(models.Model):
    CHANNELS = [('call', 'Call'), ('whatsapp', 'WhatsApp')]
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='crm_contact_intents')
    lead = models.ForeignKey('crm.Lead', on_delete=models.CASCADE, related_name='contact_intents')
    channel = models.CharField(max_length=10, choices=CHANNELS)
    page = models.CharField(max_length=30, blank=True)
    clicked_at = models.DateTimeField(default=timezone.now, db_index=True)
    activity = models.ForeignKey('crm.LeadActivity', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
                                 help_text='The logged call or message that followed this click.')
    logged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-clicked_at']
        indexes = [models.Index(fields=['user', 'clicked_at'])]
