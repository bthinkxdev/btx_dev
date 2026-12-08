"""Permanently delete the leads of one lead source, or all lost leads, with their follow-ups and other lead records.

    python manage.py crm_delete_leads "Google Places"            # preview only, changes nothing
    python manage.py crm_delete_leads "Google Places" --apply    # save a backup file, then delete
    python manage.py crm_delete_leads --lost                     # preview, and write the Excel list of lost leads
    python manage.py crm_delete_leads --lost --apply             # write the Excel list, save a backup, then delete

Leads that became real business are not deleted: won, linked to a client, or with a quotation, project or commission.
With --lost those are archived instead, so they leave the lead list. The audit log is never touched.
Undo a deletion with: python manage.py loaddata <the backup file>
"""
from __future__ import annotations

import os
from collections import Counter
from datetime import datetime
from itertools import chain
from pathlib import Path

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core import serializers
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from crm.core import audit
from crm.core.views import _csv_safe
from crm.models import (ApprovalRequest, Attachment, ChatSession, Client, CommissionEntry, ContactIntent, DayEvidence,
                        DeskAction, DuplicateCandidate, FollowUp, Lead, LeadActivity, LeadAssignment, LeadInbox,
                        LeadSource, Notification, Project, Quotation, StageHistory, WebinarLead)
from crm.modules.leads import services as lead_services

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


def actions(leads, why):
    """{lead id: what happens to a lost lead}, in the words used in the Excel file."""
    out = {}
    for lead in leads:
        if lead.pk not in why:
            out[lead.pk] = 'Delete'
            continue
        blockers = [] if lead.archived_at else lead_services.archive_blockers(lead)
        out[lead.pk] = f'Stays (has {" and ".join(blockers)})' if blockers else f'Archive ({why[lead.pk]})'
    return out


def write_excel(ids, action, path):
    def when(value):
        return timezone.localtime(value).strftime('%d-%m-%Y') if value else ''

    def cell(value):
        return _csv_safe(ILLEGAL_CHARACTERS_RE.sub('', value)) if isinstance(value, str) else value

    last = {}
    for lead_id, summary in (LeadActivity.objects.filter(lead__in=ids, kind__in=WORKED)
                             .order_by('occurred_at', 'id').values_list('lead_id', 'summary')):
        if summary:
            last[lead_id] = summary
    wb = Workbook()
    ws = wb.active
    ws.title = 'Lost leads'
    ws.append(['Lead ID', 'Name', 'Company', 'Phone', 'Other phone', 'Email', 'City', 'Source', 'Owner', 'Value',
               'Lost reason', 'Lost notes', 'Competitor', 'Their price', 'Lost on', 'Created on', 'Come back on',
               'Notes', 'Last call or note', 'Action'])
    for lead in Lead.objects.filter(pk__in=ids).select_related('source', 'owner').order_by('pk'):
        owner = (lead.owner.get_full_name() or lead.owner.username) if lead.owner else ''
        ws.append([cell(v) for v in (
            lead.pk, lead.name, lead.company, lead.phone, lead.alt_phone, lead.email, lead.city, lead.source.name, owner,
            lead.value, lead.get_lost_reason_display(), lead.lost_notes, lead.lost_competitor, lead.lost_price,
            when(lead.lost_at), when(lead.created_at),
            lead.win_back_date.strftime('%d-%m-%Y') if lead.win_back_date else '',
            lead.notes[:32000], last.get(lead.pk, '')[:32000], action[lead.pk])])
    for column, width in zip('ABCDEFGHIJKLMNOPQRST', (9, 26, 26, 16, 16, 28, 14, 18, 16, 12, 22, 40, 18, 12, 12, 12, 13, 40, 40, 28)):
        ws.column_dimensions[column].width = width
    ws.freeze_panes = 'C2'
    ws.auto_filter.ref = ws.dimensions
    wb.save(path)
    os.chmod(path, 0o600)


class Command(BaseCommand):
    help = 'Permanently delete the leads of one lead source, or all lost leads (preview unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('source', nargs='?', help='Lead source name, e.g. "Google Places".')
        parser.add_argument('--lost', action='store_true', help='Lost leads (of that source, or of every source).')
        parser.add_argument('--apply', action='store_true', help='Really delete. Without this no lead changes.')
        parser.add_argument('--backup-dir', default=str(Path.home() / 'db-backups'))
        parser.add_argument('--excel-dir', default=str(settings.BASE_DIR), help='Where the --lost Excel file goes.')

    def handle(self, *args, source, lost, apply, backup_dir, excel_dir, **options):
        if not source and not lost:
            raise CommandError('Name a lead source, or use --lost.')
        found = None
        if source:
            found = LeadSource.objects.filter(name__iexact=source.strip()).first()
            if not found:
                names = ', '.join(LeadSource.objects.values_list('name', flat=True))
                raise CommandError(f'No lead source called "{source}". Sources: {names}')
        with transaction.atomic():
            self._run(found, lost, apply, Path(backup_dir), Path(excel_dir))

    def _run(self, source, lost, apply, folder, excel_dir):
        selected = Lead.objects.select_for_update()
        if source:
            selected = selected.filter(source=source)
        if lost:
            selected = selected.filter(stage='lost')
        leads = list(selected)
        why = kept_leads(leads)
        doomed = [lead for lead in leads if lead.pk not in why]
        ids = [lead.pk for lead in doomed]

        name = ' '.join(filter(None, [source and f'Source: {source.name}.', lost and 'Lost leads only.']))
        self.stdout.write(f'{name} Leads: {len(leads)}. To delete: {len(ids)}. Kept: {len(why)}.')
        for reason, n in sorted(Counter(why.values()).items()):
            self.stdout.write(f'  kept, {reason}: {n}')
        if lost and leads:
            action = actions(leads, why)
            excel = excel_dir / f'lost-leads-{datetime.now():%Y%m%d-%H%M%S}.xlsx'
            write_excel([lead.pk for lead in leads], action, excel)
            self.stdout.write(f'Excel file: {excel}')
            back = sum(1 for lead in leads if lead.win_back_date)
            if back:
                self.stdout.write(f'{back} of them have a date to contact them again (column "Come back on").')
            if apply:
                self._archive([lead for lead in leads if lead.pk in why and not lead.archived_at])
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
            self.stdout.write('\nPREVIEW ONLY. No lead was changed. Run again with --apply to delete.')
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
        audit.log('lead.bulk_deleted', object_type='leadsource' if source else 'lead',
                  object_id=str(source.pk) if source else '', object_repr=source.name if source else 'lost leads',
                  reason='crm_delete_leads command', changes={'leads': len(ids), 'kept': len(why), 'lost_only': lost, **counts})
        self.stdout.write(self.style.SUCCESS(
            f'Deleted {len(ids)} leads. To undo: python manage.py loaddata "{backup}"'))

    def _archive(self, leads):
        done = 0
        for lead in leads:
            try:
                lead_services.archive(lead, None, 'Lost lead removed from the lead list')
                done += 1
            except ValidationError as exc:
                self.stdout.write(f'  lead {lead.pk} stays: {" ".join(exc.messages)}')
        if done:
            self.stdout.write(f'Archived {done} kept leads.')
