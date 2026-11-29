"""The photo tables became the work engine by renaming, not copying. These tests build rows the way production holds them, run the
migration forwards, check that every row and every link survived, then run it backwards."""
from __future__ import annotations

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

BEFORE = [('crm', '0022_image_voice')]
AFTER = [('crm', '0023_work_engine')]


class PhotoToWorkMigrationTests(TransactionTestCase):
    def setUp(self):
        self.executor = MigrationExecutor(connection)
        self.executor.migrate(BEFORE)
        apps = self.executor.loader.project_state(BEFORE).apps
        User = apps.get_model('auth', 'User')
        Client = apps.get_model('crm', 'Client')
        Role = apps.get_model('crm', 'Role')
        Sub = apps.get_model('crm', 'ImageSubmission')
        Asset = apps.get_model('crm', 'ImageAsset')
        Version = apps.get_model('crm', 'ImageVersion')
        Event = apps.get_model('crm', 'ImageEvent')
        Voice = apps.get_model('crm', 'ImageVoice')
        Access = apps.get_model('crm', 'ClientAccess')
        self.owner = User.objects.create(username='owner1')
        self.portal_user = User.objects.create(username='client1')
        self.client_row = Client.objects.create(legal_name='Old Co', display_name='Old Co', owner=self.owner, billing_state='32')
        Access.objects.create(user=self.portal_user, client=self.client_row)
        self.sub = Sub.objects.create(number='SUB-0001', client=self.client_row, submitted_by=self.portal_user, batch_token='b1', note='Remove the background')
        self.a1 = Asset.objects.create(number='IMG-0001', submission=self.sub, client=self.client_row, title='one.jpg', status='editing',
                                       editor=self.owner, instructions='Remove the background')
        self.a2 = Asset.objects.create(number='IMG-0002', submission=self.sub, client=self.client_row, title='two.jpg', status='new')
        self.v1 = Version.objects.create(asset=self.a1, kind='original', number=1, label='Original', storage_key='client-1/image-1/v1-aa.jpg', thumb_key='t',
                                         original_name='one.jpg', mime_type='image/jpeg', size=10, sha256='x', uploaded_by=self.portal_user)
        self.e1 = Event.objects.create(submission=self.sub, asset=self.a1, kind='uploaded', summary='Client uploaded one.jpg', visibility='client')
        self.e2 = Event.objects.create(submission=self.sub, asset=self.a2, kind='image_added', summary='Added two.jpg', visibility='client')
        self.e3 = Event.objects.create(submission=self.sub, kind='submitted', summary='Sent 2 photos', visibility='client')
        self.voice = Voice.objects.create(submission=self.sub, asset=None, author=self.portal_user, storage_key='client-1/voice/a.webm',
                                          mime_type='audio/webm', size=100, seconds=7)
        self.sales = Role.objects.create(code='sales_executive_t', name='Sales T', home='crm:my_day', grants={'images': {'view': 'own', 'create': 'own'}, 'leads': {'view': 'own'}})
        self.photo_client = Role.objects.create(code='image_client_t', name='Client T', home='crm:image_home', grants={'images': {'view': 'own'}})
        self.already_new = Role.objects.create(code='odd_t', name='Odd T', home='crm:my_day', grants={'images': {'view': 'own'}, 'studio': {'view': 'company'}})

    def tearDown(self):
        # leave the test database at the latest schema for whatever runs next
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def forward(self):
        executor = MigrationExecutor(connection)
        executor.migrate(AFTER)
        return executor.loader.project_state(AFTER).apps

    def test_every_row_and_every_link_survives_the_rename(self):
        apps = self.forward()
        Requirement = apps.get_model('crm', 'Requirement')
        WorkTask = apps.get_model('crm', 'WorkTask')
        WorkVersion = apps.get_model('crm', 'WorkVersion')
        WorkEvent = apps.get_model('crm', 'WorkEvent')
        WorkVoice = apps.get_model('crm', 'WorkVoice')
        req = Requirement.objects.get()
        self.assertEqual((req.pk, req.number, req.note, req.category), (self.sub.pk, 'SUB-0001', 'Remove the background', 'photo_edit'))
        tasks = list(WorkTask.objects.order_by('id'))
        self.assertEqual([(t.pk, t.number, t.status, t.requirement_id, t.category) for t in tasks],
                         [(self.a1.pk, 'IMG-0001', 'editing', req.pk, 'photo_edit'), (self.a2.pk, 'IMG-0002', 'new', req.pk, 'photo_edit')])
        self.assertEqual((tasks[0].editor_id, tasks[0].instructions), (self.owner.pk, 'Remove the background'))
        v = WorkVersion.objects.get()
        self.assertEqual((v.pk, v.task_id, v.storage_key), (self.v1.pk, self.a1.pk, 'client-1/image-1/v1-aa.jpg'))   # files are found where they always were
        self.assertEqual(WorkEvent.objects.count(), 3)
        self.assertEqual(WorkEvent.objects.get(pk=self.e1.pk).task_id, self.a1.pk)
        self.assertEqual(WorkEvent.objects.get(pk=self.e3.pk).task_id, None)
        self.assertEqual(WorkEvent.objects.get(pk=self.e2.pk).kind, 'task_added')                                  # the one kind that carried the old word
        voice = WorkVoice.objects.get()
        self.assertEqual((voice.requirement_id, voice.task_id, voice.seconds), (req.pk, None, 7))
        self.assertEqual(req.tasks.count(), 2)

    def test_the_tables_were_renamed_in_place_not_copied(self):
        self.forward()
        tables = set(connection.introspection.table_names())
        for new in ('crm_requirement', 'crm_worktask', 'crm_workversion', 'crm_workevent', 'crm_workvoice', 'crm_clientaccess'):
            self.assertIn(new, tables)
        for old in ('crm_imagesubmission', 'crm_imageasset', 'crm_imageversion', 'crm_imageevent', 'crm_imagevoice'):
            self.assertNotIn(old, tables)

    def test_permissions_and_landing_pages_move_with_the_module(self):
        apps = self.forward()
        Role = apps.get_model('crm', 'Role')
        sales = Role.objects.get(code='sales_executive_t')
        self.assertEqual(sales.grants, {'studio': {'view': 'own', 'create': 'own'}, 'leads': {'view': 'own'}})
        photo_client = Role.objects.get(code='image_client_t')
        self.assertEqual((photo_client.grants, photo_client.home), ({'studio': {'view': 'own'}}, 'crm:studio_home'))
        self.assertEqual(sales.home, 'crm:my_day')                                                                     # untouched
        odd = Role.objects.get(code='odd_t')
        self.assertEqual(odd.grants, {'studio': {'view': 'company'}})                                                  # an existing newer grant is never overwritten

    def test_it_runs_backwards_without_losing_anything(self):
        self.forward()
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        apps = executor.loader.project_state(BEFORE).apps
        self.assertEqual(apps.get_model('crm', 'ImageSubmission').objects.count(), 1)
        self.assertEqual(apps.get_model('crm', 'ImageAsset').objects.count(), 2)
        self.assertEqual(apps.get_model('crm', 'ImageVersion').objects.get().asset_id, self.a1.pk)
        self.assertEqual(apps.get_model('crm', 'ImageEvent').objects.get(pk=self.e2.pk).kind, 'image_added')
        Role = apps.get_model('crm', 'Role')
        self.assertEqual(Role.objects.get(code='image_client_t').home, 'crm:image_home')
        self.assertIn('images', Role.objects.get(code='sales_executive_t').grants)
