"""Permanently delete every lead of one lead source, with its follow-ups and other lead records.

    python manage.py crm_delete_leads "Google Places"            # preview only, changes nothing
    python manage.py crm_delete_leads "Google Places" --apply    # save a backup file, then delete

Leads that became real business are kept: won, linked to a client, or with a quotation, project or commission.
The audit log is never touched. Undo with: python manage.py loaddata <the backup file>
"""
from __future__ import annotations

import os
from collections import Counter
from datetime import datetime
from itertools import chain
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.core import serializers
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse

from crm.core import audit
from crm.models import (ApprovalRequest, Attachment, ChatSession, Client, CommissionEntry, ContactIntent, DayEvidence,
                        DeskAction, DuplicateCandidate, FollowUp, Lead, LeadActivity, LeadAssignment, LeadInbox,
                        LeadSource, Notification, Project, Quotation, StageHistory, WebinarLead)

WORKED = ('call', 'meeting', 'note', 'email', 'whatsapp')


def kept_leads(leads):
    """{lead id: why it must stay}."""
    ids = [lead.pk for lead in leads]
    why = {}
    for lead in leads:
        if lead.stage == 'won':
            why[lead.pk] = 'won'
        elif lead.client_id:
            why[lead.pk] = 'linked to a client'
    for model, field, reason in ((Client, 'source_lead', 'a client came from it'), (Quotation, 'lead', 'has a quotation'),
                                 (Project, 'lead', 'has a project'), (CommissionEntry, 'lead', 'has a commission')):
        for pk in model._base_manager.filter(**{f'{field}__in': ids}).values_list(f'{field}_id', flat=True):
            why.setdefault(pk, reason)
    # A lead that holds another lead we are keeping (merged into it) has to stay too.
    while True:
        staying = Lead.objects.filter(merged_into__in=[i for i in ids if i not in why]).exclude(
            pk__in=[i for i in ids if i not in why])
        new = set(staying.values_list('merged_into_id', flat=True)) - set(why)
        if not new:
            return why
        why.update(dict.fromkeys(new, 'another lead was merged into it'))


def records(ids):
    """Rows removed with the leads, in the order they have to be deleted."""
    on_lead = {'content_type': ContentType.objects.get_for_model(Lead), 'object_id__in': [str(i) for i in ids]}
    return [
        ('duplicate pairs', DuplicateCandidate.objects.filter(Q(lead_a__in=ids) | Q(lead_b__in=ids))),
        ('inbound enquiries', LeadInbox.objects.filter(lead__in=ids)),
        ('activities (calls, notes, history)', LeadActivity.objects.filter(lead__in=ids)),
        ('follow-ups', FollowUp.objects.filter(lead__in=ids)),
        ('stage changes', StageHistory.objects.filter(lead__in=ids)),
        ('assignments', LeadAssignment.objects.filter(lead__in=ids)),
        ('Close Day screenshots', DayEvidence.objects.filter(lead__in=ids)),
        ('call and WhatsApp clicks', ContactIntent.objects.filter(lead__in=ids)),
        ('approval requests', ApprovalRequest.objects.filter(**on_lead)),
        ('attachments', Attachment.objects.filter(**on_lead)),
        ('notifications', Notification.objects.filter(url__in=[reverse('crm:lead_detail', args=[i]) for i in ids])),
    ]


def unlinked(ids):
    """Rows that stay, but stop pointing at a deleted lead."""
    return [model.objects.filter(lead__in=ids) for model in (WebinarLead, ChatSession, DeskAction)]


class Command(BaseCommand):
    help = 'Permanently delete the leads of one lead source (preview unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('source', help='Lead source name, e.g. "Google Places".')
        parser.add_argument('--apply', action='store_true', help='Really delete. Without this nothing changes.')
        parser.add_argument('--backup-dir', default=str(Path.home() / 'db-backups'))

    def handle(self, *args, source, apply, backup_dir, **options):
        found = LeadSource.objects.filter(name__iexact=source.strip()).first()
        if not found:
            names = ', '.join(LeadSource.objects.values_list('name', flat=True))
            raise CommandError(f'No lead source called "{source}". Sources: {names}')
        with transaction.atomic():
            self._run(found, apply, Path(backup_dir))

    def _run(self, source, apply, folder):
        leads = list(Lead.objects.select_for_update().filter(source=source))
        why = kept_leads(leads)
        doomed = [lead for lead in leads if lead.pk not in why]
        ids = [lead.pk for lead in doomed]

        self.stdout.write(f'Source: {source.name}. Leads: {len(leads)}. To delete: {len(ids)}. Kept: {len(why)}.')
        for reason, n in sorted(Counter(why.values()).items()):
            self.stdout.write(f'  kept, {reason}: {n}')
        if not ids:
            self.stdout.write('Nothing to delete.')
            return
        stages = Counter(lead.get_stage_display() for lead in doomed)
        self.stdout.write('To delete, by stage: ' + ', '.join(f'{k} {v}' for k, v in stages.most_common()))
        worked = LeadActivity.objects.filter(lead__in=ids, kind__in=WORKED, actor__isnull=False)
        self.stdout.write(f'Of these, {worked.values("lead").distinct().count()} have calls, meetings or notes logged by your team.')
        rows = records(ids)
        counts = {label: qs.count() for label, qs in rows}
        for label, n in counts.items():
            if n:
                self.stdout.write(f'  {label}: {n}')

        if not apply:
            self.stdout.write('\nPREVIEW ONLY. Nothing was changed. Run again with --apply to delete.')
            return

        links = unlinked(ids)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        backup = folder / f'deleted-leads-{datetime.now():%Y%m%d-%H%M%S}.json'
        data = serializers.serialize('json', chain(doomed, *(qs for _, qs in rows), *links))
        with open(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as fh:
            fh.write(data)
        self.stdout.write(f'\nBackup saved: {backup}')

        for qs in links:
            qs.update(lead=None)
        for _, qs in rows:
            qs.delete()
        Lead.objects.filter(merged_into__in=ids).update(merged_into=None)
        Lead.objects.filter(pk__in=ids).delete()
        audit.log('lead.bulk_deleted', object_type='leadsource', object_id=str(source.pk), object_repr=source.name,
                  reason='crm_delete_leads command', changes={'leads': len(ids), 'kept': len(why), **counts})
        self.stdout.write(self.style.SUCCESS(
            f'Deleted {len(ids)} leads. To undo: python manage.py loaddata "{backup}"'))
