"""crm_delete_leads: only the named source goes, real business stays, and the backup brings everything back."""
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import CommandError, call_command
from django.utils import timezone
from openpyxl import load_workbook

from crm.models import FollowUp, Lead, LeadActivity, LeadAssignment, LeadSource, Notification, StageHistory

from .base import CrmTestCase


class DeleteLeadsTests(CrmTestCase):
    def setUp(self):
        super().setUp()
        self.places = LeadSource.objects.create(name='Google Places', channel='google')
        self.other = LeadSource.objects.create(name='Walk in', channel='manual')
        self.folder = Path(tempfile.mkdtemp())

    def lead(self, source, **extra):
        owner = self.u['sales']
        lead = Lead.objects.create(name='A shop', phone='+919876500000', source=source, owner=owner,
                                   next_follow_up_at=timezone.now(), **extra)
        FollowUp.objects.create(lead=lead, due_at=timezone.now(), assignee=owner)
        LeadActivity.objects.create(lead=lead, kind='call', actor=owner)
        StageHistory.objects.create(lead=lead, to_stage='new')
        LeadAssignment.objects.create(lead=lead, to_user=owner)
        Notification.objects.create(user=owner, event_type='lead', title='New lead', url=f'/crm/leads/{lead.pk}/')
        return lead

    def run_command(self, *args):
        out = StringIO()
        call_command('crm_delete_leads', 'google places', *args, '--backup-dir', str(self.folder), stdout=out)
        return out.getvalue()

    def test_preview_changes_nothing(self):
        self.lead(self.places)
        self.assertIn('PREVIEW ONLY', self.run_command())
        self.assertEqual((Lead.objects.count(), FollowUp.objects.count()), (1, 1))
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_apply_deletes_only_that_source_and_keeps_real_business(self):
        gone, other = self.lead(self.places), self.lead(self.other)
        won = self.lead(self.places, stage='won')
        holder = self.lead(self.places)
        self.lead(self.other, merged_into=holder)
        merged = self.lead(self.places, merged_into=gone)
        out = self.run_command('--apply')
        self.assertIn('Deleted 2 leads', out)
        self.assertFalse(Lead.objects.filter(pk__in=[gone.pk, merged.pk]).exists())
        self.assertEqual(Lead.objects.filter(pk__in=[other.pk, won.pk, holder.pk]).count(), 3)
        for model in (FollowUp, LeadActivity, StageHistory, LeadAssignment):
            self.assertEqual(model.objects.count(), 4, model.__name__)
        self.assertFalse(Notification.objects.filter(url=f'/crm/leads/{gone.pk}/').exists())
        self.assertTrue(LeadSource.objects.filter(pk=self.places.pk).exists())

    def test_the_backup_brings_everything_back(self):
        gone = self.lead(self.places)
        self.run_command('--apply')
        self.assertEqual(Lead.objects.count(), 0)
        backup, = self.folder.iterdir()
        call_command('loaddata', str(backup), verbosity=0)
        self.assertEqual(Lead.objects.get().pk, gone.pk)
        self.assertEqual((FollowUp.objects.count(), LeadActivity.objects.count()), (1, 1))

    def test_lost_leads_go_to_excel_and_then_leave_the_list(self):
        gone = self.lead(self.other, stage='lost', lost_reason='price', lost_notes='=1+1')
        also = self.lead(self.places, stage='lost', lost_reason='no_response')
        billed = self.lead(self.other, stage='lost', lost_reason='price', client=self.client_obj)
        open_one = self.lead(self.other)

        def run(*args):
            out = StringIO()
            call_command('crm_delete_leads', '--lost', *args, '--backup-dir', str(self.folder),
                         '--excel-dir', str(self.folder), stdout=out)
            return out.getvalue()

        run()
        self.assertEqual(Lead.objects.count(), 4)
        excel, = self.folder.glob('*.xlsx')
        rows = list(load_workbook(excel).active.values)
        self.assertEqual([r[0] for r in rows[1:]], [gone.pk, also.pk, billed.pk])
        self.assertEqual([r[-1] for r in rows[1:]], ['Delete', 'Delete', 'Archive (linked to a client)'])
        self.assertEqual((rows[1][3], rows[1][11]), ('+919876500000', "'=1+1"))
        excel.unlink()

        self.assertIn('Deleted 2 leads', run('--apply'))
        self.assertEqual(set(Lead.objects.values_list('pk', flat=True)), {billed.pk, open_one.pk})
        self.assertIsNotNone(Lead.objects.get(pk=billed.pk).archived_at)
        self.assertEqual(len(list(self.folder.glob('*.xlsx'))), 1)

    def test_a_source_or_lost_is_required(self):
        with self.assertRaises(CommandError):
            call_command('crm_delete_leads')

    def test_unknown_source_is_refused(self):
        with self.assertRaises(CommandError):
            call_command('crm_delete_leads', 'Nowhere')
