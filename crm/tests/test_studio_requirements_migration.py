"""Migration 0025 against data as it stood before: the editor column was renamed, team-only instructions became coordinator notes, and
the question sets and the new roles were seeded. Run forwards, check, run backwards."""
from __future__ import annotations

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

BEFORE = [('crm', '0024_retainer_stability')]
AFTER = [('crm', '0025_studio_requirements')]


class StudioRequirementsMigrationTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        apps = executor.loader.project_state(BEFORE).apps
        User = apps.get_model('auth', 'User')
        Client = apps.get_model('crm', 'Client')
        Requirement = apps.get_model('crm', 'Requirement')
        WorkTask = apps.get_model('crm', 'WorkTask')
        self.editor = User.objects.create(username='editor-m')
        client = Client.objects.create(legal_name='Mig Co', display_name='Mig Co', owner=self.editor, billing_state='32')
        req = Requirement.objects.create(number='SUB-9001', client=client, submitted_by=self.editor, batch_token='mig1')
        self.noted = WorkTask.objects.create(number='IMG-9001', requirement=req, client=client, title='a.jpg', editor=self.editor,
                                             internal_instructions='Mind the logo edges')
        self.plain = WorkTask.objects.create(number='IMG-9002', requirement=req, client=client, title='b.jpg')

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def _go(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return MigrationExecutor(connection).loader.project_state(target).apps

    def test_forwards_keeps_the_people_turns_instructions_into_notes_and_seeds(self):
        apps = self._go(AFTER)
        WorkTask = apps.get_model('crm', 'WorkTask')
        Note = apps.get_model('crm', 'WorkNote')
        self.assertEqual(WorkTask.objects.get(pk=self.noted.pk).assignee_id, self.editor.pk)
        note = Note.objects.get(task_id=self.noted.pk)
        self.assertEqual((note.kind, note.body, note.shared), ('coordinator', 'Mind the logo edges', False))
        self.assertFalse(Note.objects.filter(task_id=self.plain.pk).exists())
        self.assertTrue(apps.get_model('crm', 'BriefField').objects.filter(category='video').exists())
        codes = set(apps.get_model('crm', 'Role').objects.values_list('code', flat=True))
        self.assertTrue({'studio_supervisor', 'creative_specialist', 'ads_expert'} <= codes)

    def test_backwards_gives_the_old_columns_back_with_their_contents(self):
        self._go(AFTER)
        apps = self._go(BEFORE)
        task = apps.get_model('crm', 'WorkTask').objects.get(pk=self.noted.pk)
        self.assertEqual((task.editor_id, task.internal_instructions), (self.editor.pk, 'Mind the logo edges'))
