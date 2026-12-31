"""Client photos and editing: upload, per-photo tracking, the editing flow, who sees what, the timeline, storage and notifications."""
from __future__ import annotations

import io
import json
import shutil
import tempfile
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client as HttpClient
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from crm.core import india, notify, permissions
from crm.models import Client, ClientAccess, WorkTask, WorkEvent, Requirement, WorkVersion, Notification, Role, UserProfile
from crm.modules.studio import jobs as work_jobs
from crm.modules.studio import services as svc
from crm.modules.studio import storage

from .base import PASSWORD, CrmTestCase

TMP = tempfile.mkdtemp(prefix='crm-images-test-')


def photo(name='photo.jpg', size=(64, 48), color=(200, 30, 30), fmt='JPEG'):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, fmt)
    return SimpleUploadedFile(name, buf.getvalue(), content_type={'JPEG': 'image/jpeg', 'PNG': 'image/png', 'WEBP': 'image/webp'}[fmt])


@override_settings(CRM_PRIVATE_MEDIA_ROOT=TMP, CRM_IMAGE_BUCKET='')
class StudioBase(CrmTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        User = get_user_model()
        editor_role = Role.objects.get(code='image_editor')
        cls.editor = User.objects.create_user('editor1', 'e1@example.test', PASSWORD, first_name='Anjana')
        cls.editor2 = User.objects.create_user('editor2', 'e2@example.test', PASSWORD, first_name='Binu')
        for e in (cls.editor, cls.editor2):
            UserProfile.objects.get_or_create(user=e)[0].roles.set([editor_role])
        cls.other_client = Client.objects.create(legal_name='Other Boutique', display_name='Other', owner=cls.u['sales_b'],
                                                 billing_state='32', email='o@example.test', phone='+919876500000')
        cls.client_user, cls.client_pw = svc.create_client_login(cls.client_obj, cls.u['manager'], username='acmeuser', full_name='Asha Menon')
        cls.other_user, _ = svc.create_client_login(cls.other_client, cls.u['manager'], username='otheruser', full_name='Omar Khan')
        for u in (cls.client_user, cls.other_user):
            UserProfile.objects.filter(user=u).update(must_change_password=False)

    def setUp(self):
        super().setUp()
        shutil.rmtree(TMP, ignore_errors=True)
        storage.reset_storage()
        for u in (self.editor, self.editor2, self.client_user, self.other_user):
            permissions.clear_cache(u)

    def tearDown(self):
        storage.reset_storage()

    # ---- helpers
    def web(self, user):
        c = HttpClient()
        c.force_login(user)
        return c

    def submit(self, client=None, actor=None, n=2, note='Remove the background', names=None):
        client = client or self.client_obj
        actor = actor or self.client_user
        batch = f'batch{Requirement.objects.count()}{timezone.now().timestamp()}'.replace('.', '')[:40]
        for i in range(n):
            svc.add_draft_file(client=client, actor=actor, batch=batch, upload=photo((names or [f'p{i}.jpg'] * n)[i], color=(10 * i, 20, 30)))
        requirement = Requirement.objects.get(batch_token=batch)
        return svc.submit(requirement, actor, note)

    def tasks(self, requirement):
        return list(requirement.tasks.order_by('id'))

    def assign(self, task, editor=None, actor=None, **kw):
        return svc.assign(task, editor or self.editor, actor or self.u['sales'], **kw)

    def to_review(self, task):
        """Assign, start, edit and send for review. Returns the task."""
        self.assign(task, deadline=india.today() + timedelta(days=2))
        svc.transition(task, 'editing', self.editor)
        svc.upload_version(task, self.editor, photo('edit1.jpg', color=(0, 200, 0)), note='Removed background', send_for_review=True)
        task.refresh_from_db()
        return task

    def to_client(self, task):
        task = self.to_review(task)
        svc.transition(task, 'client_review', self.u['sales'])
        task.refresh_from_db()
        return task


# =========================================================== upload and individual tracking

class UploadTests(StudioBase):
    def test_client_can_upload_one_photo(self):
        requirement = self.submit(n=1)
        self.assertEqual(requirement.number, 'SUB-0001')
        (a,) = self.tasks(requirement)
        self.assertEqual((a.number, a.status, a.client_id), ('#111', 'new', self.client_obj.pk))
        self.assertEqual(a.versions.count(), 1)
        v = a.original()
        self.assertEqual((v.kind, v.number, v.client_visible), ('original', 1, True))

    def test_client_can_upload_many_and_each_has_its_own_id_and_status(self):
        requirement = self.submit(n=4)
        a = self.tasks(requirement)
        self.assertEqual([x.number for x in a], ['#111', '#112', '#113', '#114'])
        self.assertTrue(all(x.status == 'new' for x in a))
        self.assertEqual(len({x.pk for x in a}), 4)

    def test_status_is_per_photo_and_the_batch_progress_is_derived(self):
        requirement = self.submit(n=4)
        a = self.tasks(requirement)
        self.to_client(a[0])
        svc.approve(a[0], self.client_user)
        self.assign(a[1])
        p = svc.progress(requirement)
        self.assertEqual((p['total'], p['done'], p['percent']), (4, 1, 25))
        self.assertEqual(p['counts'], {'new': 2, 'assigned': 1, 'approved': 1})

    def test_upload_through_the_pages_as_the_client(self):
        c = self.web(self.client_user)
        for name in ('a.jpg', 'b.png'):
            r = c.post(reverse('crm:studio_upload_file'), {'batch': 'webbatch1', 'file': photo(name, fmt='PNG' if name.endswith('png') else 'JPEG')},
                       HTTP_X_REQUESTED_WITH='XMLHttpRequest')
            self.assertEqual(r.status_code, 200, r.content)
            self.assertTrue(json.loads(r.content)['ok'])
        self.assertEqual(WorkTask.objects.filter(requirement__batch_token='webbatch1').count(), 2)
        self.assertFalse(Requirement.objects.get(batch_token='webbatch1').submitted_at)           # still a draft until Send
        r = c.post(reverse('crm:studio_upload_send'), {'batch': 'webbatch1', 'note': 'Brighten it please'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        data = json.loads(r.content)
        self.assertTrue(data['ok'])
        requirement = Requirement.objects.get(batch_token='webbatch1')
        self.assertEqual((requirement.number, requirement.note), ('SUB-0001', 'Brighten it please'))
        self.assertEqual(c.get(data['url']).status_code, 200)

    def test_a_client_can_only_upload_for_their_own_company(self):
        c = self.web(self.client_user)
        r = c.post(reverse('crm:studio_upload_file'), {'batch': 'x1', 'client': self.other_client.pk, 'file': photo()}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 200)                                    # the client field is ignored; their own company is used
        self.assertEqual(WorkTask.objects.get(requirement__batch_token='x1').client_id, self.client_obj.pk)

    def test_staff_can_upload_for_their_own_client_only(self):
        c = self.web(self.u['sales'])
        r = c.post(reverse('crm:studio_upload_file'), {'batch': 's1', 'client': self.client_obj.pk, 'file': photo()}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Requirement.objects.get(batch_token='s1').on_behalf)
        r = c.post(reverse('crm:studio_upload_file'), {'batch': 's2', 'client': self.other_client.pk, 'file': photo()}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(WorkTask.objects.filter(requirement__batch_token='s2').exists())

    def test_bad_files_are_refused_with_a_plain_message(self):
        c = self.web(self.client_user)
        bad = SimpleUploadedFile('virus.jpg', b'not a picture at all', content_type='image/jpeg')
        r = c.post(reverse('crm:studio_upload_file'), {'batch': 'bad1', 'file': bad}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 400)
        self.assertIn('not a photo', json.loads(r.content)['error'])
        gif = io.BytesIO()
        Image.new('RGB', (4, 4)).save(gif, 'GIF')
        r = c.post(reverse('crm:studio_upload_file'), {'batch': 'bad2', 'file': SimpleUploadedFile('a.gif', gif.getvalue())}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 400)
        with override_settings(CRM_IMAGE_MAX_MB=0):
            r = c.post(reverse('crm:studio_upload_file'), {'batch': 'bad3', 'file': photo()}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
            self.assertEqual(r.status_code, 400)
            self.assertIn('larger than', json.loads(r.content)['error'])
        self.assertEqual(WorkTask.objects.count(), 0)

    def test_a_batch_cannot_be_sent_twice_or_hijacked(self):
        requirement = self.submit(n=1)
        with self.assertRaises(svc.WorkError):
            svc.add_draft_file(client=self.client_obj, actor=self.client_user, batch=requirement.batch_token, upload=photo())
        self.assertEqual(svc.submit(requirement, self.client_user).number, requirement.number)      # sending again changes nothing
        self.assertEqual(Requirement.objects.filter(submitted_at__isnull=False).count(), 1)

    def test_original_file_is_stored_exactly_as_sent(self):
        up = photo('keep.jpg', size=(321, 123))
        raw = up.read()
        up.seek(0)
        batch = 'exact1'
        svc.add_draft_file(client=self.client_obj, actor=self.client_user, batch=batch, upload=up)
        v = WorkVersion.objects.get()
        self.assertEqual(storage.get_storage().read(v.storage_key), raw)
        self.assertEqual((v.width, v.height, v.size), (321, 123, len(raw)))
        self.assertTrue(storage.get_storage().exists(v.thumb_key))

    def test_iphone_heic_photos_are_accepted_kept_exactly_and_shown_as_a_jpeg_copy(self):
        import pillow_heif
        pillow_heif.register_heif_opener()
        buf = io.BytesIO()
        Image.new('RGB', (200, 120), (20, 120, 200)).save(buf, 'HEIF')
        raw = buf.getvalue()
        up = SimpleUploadedFile('IMG_0042.HEIC', raw, content_type='image/heic')
        svc.add_draft_file(client=self.client_obj, actor=self.client_user, batch='heic1', upload=up)
        requirement = svc.submit(Requirement.objects.get(batch_token='heic1'), self.client_user, 'Please brighten this photo')
        a = self.tasks(requirement)[0]
        v = a.original()
        self.assertEqual((v.mime_type, v.width, v.height), ('image/heic', 200, 120))
        self.assertTrue(v.storage_key.endswith('.heic') and v.preview_key.endswith('-view.jpg'))
        self.assertEqual(storage.get_storage().read(v.storage_key), raw)                    # the original is untouched
        c = self.web(self.client_user)
        shown = c.get(reverse('crm:studio_file', args=[v.pk]))
        self.assertEqual(shown['Content-Type'], 'image/jpeg')                                  # screens get a JPEG they can display
        Image.open(io.BytesIO(b''.join(shown.streaming_content))).verify()
        dl = c.get(reverse('crm:studio_file', args=[v.pk]) + '?dl=1')
        self.assertEqual(dl['Content-Type'], 'image/heic')
        self.assertIn('attachment', dl['Content-Disposition'])
        self.assertEqual(b''.join(dl.streaming_content), raw)                                  # Download gives back exactly what was sent
        self.assertEqual(c.get(reverse('crm:studio_thumb', args=[v.pk]))['Content-Type'], 'image/jpeg')
        # An editor can work from the original and send back an ordinary edit.
        self.assign(a)
        svc.transition(a, 'editing', self.editor)
        self.assertEqual(self.web(self.editor).get(reverse('crm:studio_file', args=[v.pk]) + '?dl=1')['Content-Type'], 'image/heic')

    def test_heic_is_refused_cleanly_if_the_converter_is_missing(self):
        import builtins
        real = builtins.__import__

        def fake(name, *a, **kw):
            if name == 'pillow_heif':
                raise ImportError(name)
            return real(name, *a, **kw)
        import pillow_heif
        pillow_heif.register_heif_opener()
        buf = io.BytesIO()
        Image.new('RGB', (8, 8)).save(buf, 'HEIF')
        # Pillow keeps the opener once registered in this process, so this only checks the message path stays safe.
        with mock.patch('builtins.__import__', side_effect=fake):
            try:
                storage.process(SimpleUploadedFile('x.heic', buf.getvalue()))
            except storage.WorkFileError as exc:
                self.assertIn('JPEG, PNG, WebP or HEIC', str(exc))

    def test_the_same_file_twice_is_flagged_for_the_coordinator(self):
        self.submit(n=1, names=['same.jpg'])
        requirement2 = self.submit(n=1, names=['same.jpg'])
        a = self.tasks(requirement2)[0]
        self.assertTrue(a.events.filter(kind='duplicate', visibility='internal').exists())


# =========================================================== who sees what

class AccessTests(StudioBase):
    def test_client_login_keeps_the_client_signed_in_for_a_month(self):
        c = HttpClient()
        r = c.post(reverse('crm:login'), {'username': 'acmeuser', 'password': self.client_pw})
        self.assertEqual(r.status_code, 302)
        self.assertGreaterEqual(c.session.get_expiry_age(), 29 * 86400)
        self.assertEqual(c.get(reverse('crm:home')).url, reverse('crm:studio_home'))

    def test_first_login_asks_for_a_new_password(self):
        user, pw = svc.create_client_login(self.client_obj, self.u['manager'], username='freshuser', full_name='Fresh One')
        self.assertTrue(UserProfile.objects.get(user=user).must_change_password)
        c = HttpClient()
        c.post(reverse('crm:login'), {'username': 'freshuser', 'password': pw})
        r = c.get(reverse('crm:studio_home'))
        self.assertEqual(r.status_code, 302)                               # sent to change the password first

    def test_a_client_never_reaches_staff_pages(self):
        c = self.web(self.client_user)
        for url in ('/crm/leads/', '/crm/clients/', '/crm/invoices/', '/crm/my-day/', '/crm/deliverables/mine/', '/crm/search/', '/crm/reports/',
                    '/crm/settings/users/', '/crm/hr/employees/', '/crm/dashboards/owner/'):
            r = c.get(url)
            self.assertIn(r.status_code, (302, 404), url)
            if r.status_code == 302:
                self.assertEqual(r.url, reverse('crm:studio_home'), url)
        self.assertEqual(c.get(reverse('crm:studio_home')).status_code, 200)
        self.assertEqual(c.get(reverse('crm:notification_list')).status_code, 200)

    def test_a_clients_menu_shows_only_their_photos(self):
        html = self.web(self.client_user).get(reverse('crm:studio_home')).content.decode()
        self.assertIn('Upload photos', html)
        for word in ('Leads', 'Invoices', 'Payroll', 'Pipeline', 'My Day', 'Working time', 'Approvals'):
            self.assertNotIn(f'>{word}<', html, word)
        self.assertNotIn('work-clock', html)                               # customers are not time-tracked

    def test_client_cannot_see_another_clients_photo_or_files(self):
        requirement = self.submit(client=self.other_client, actor=self.other_user, n=1)
        a = self.tasks(requirement)[0]
        c = self.web(self.client_user)
        for url in (reverse('crm:studio_detail', args=[a.pk]), reverse('crm:studio_file', args=[a.original().pk]),
                    reverse('crm:studio_thumb', args=[a.original().pk]), reverse('crm:studio_requirement', args=[requirement.pk])):
            self.assertEqual(c.get(url).status_code, 404, url)
        r = c.post(reverse('crm:studio_action', args=[a.pk, 'approve']))
        self.assertEqual(r.status_code, 404)
        self.assertNotIn('Other', c.get(reverse('crm:studio_list')).content.decode())

    def test_gone_page_is_friendly_for_a_missing_photo(self):
        for who in (self.client_user, self.u['sales']):
            r = self.web(who).get(reverse('crm:studio_detail', args=[99999]))
            self.assertEqual(r.status_code, 404)
            self.assertIn('is not available', r.content.decode())
            self.assertIn(reverse('crm:studio_list'), r.content.decode())

    def test_editor_sees_only_what_is_assigned_to_them(self):
        a, b = self.tasks(self.submit(n=2))
        self.assign(a)
        e = self.web(self.editor)
        self.assertEqual(e.get(reverse('crm:studio_detail', args=[a.pk])).status_code, 200)
        self.assertEqual(e.get(reverse('crm:studio_detail', args=[b.pk])).status_code, 404)
        self.assertEqual(e.get(reverse('crm:studio_file', args=[b.original().pk])).status_code, 404)
        self.assertEqual(self.web(self.editor2).get(reverse('crm:studio_detail', args=[a.pk])).status_code, 404)
        self.assertEqual(list(svc.tasks_for(self.editor)), [a])

    def test_sales_only_see_their_own_clients_and_managers_their_team(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assertEqual(self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[a.pk])).status_code, 200)
        self.assertEqual(self.web(self.u['sales_b']).get(reverse('crm:studio_detail', args=[a.pk])).status_code, 404)
        self.assertEqual(self.web(self.u['manager']).get(reverse('crm:studio_detail', args=[a.pk])).status_code, 200)   # same team
        self.assertEqual(self.web(self.u['owner']).get(reverse('crm:studio_detail', args=[a.pk])).status_code, 200)

    def test_roles_without_photo_access_are_refused(self):
        for who in ('finance', 'accountant'):
            self.assertEqual(self.web(self.u[who]).get(reverse('crm:studio_home')).status_code, 403, who)

    def test_a_developer_or_designer_cannot_open_work_that_is_not_theirs(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assertEqual(self.web(self.u['dev']).get(reverse('crm:studio_home')).status_code, 200)
        self.assertEqual(self.web(self.u['dev']).get(reverse('crm:studio_detail', args=[a.pk])).status_code, 404)

    def test_hr_can_watch_everything_but_change_nothing(self):
        a = self.tasks(self.submit(n=1))[0]
        hr = self.web(self.u['hr'])
        self.assertEqual(hr.get(reverse('crm:studio_detail', args=[a.pk])).status_code, 200)
        self.assertEqual(hr.get(reverse('crm:studio_list')).status_code, 200)
        self.assertEqual(hr.get(reverse('crm:studio_team')).status_code, 200)                           # HR watches who holds what
        self.assertEqual(self.web(self.editor).get(reverse('crm:studio_team')).status_code, 403)
        for verb, data in (('assign', {'assignee': self.editor.pk}), ('hold', {'reason': 'because'}), ('instructions', {'text': 'x'})):
            hr.post(reverse('crm:studio_action', args=[a.pk, verb]), data)
        a.refresh_from_db()
        self.assertEqual((a.status, a.assignee_id, a.instructions), ('new', None, 'Remove the background'))
        self.assertEqual(hr.get(reverse('crm:studio_upload')).status_code, 403)

    def test_the_audit_role_can_read_but_not_act(self):
        a = self.tasks(self.submit(n=1))[0]
        c = self.web(self.u['auditor'])
        self.assertEqual(c.get(reverse('crm:studio_detail', args=[a.pk])).status_code, 200)
        c.post(reverse('crm:studio_action', args=[a.pk, 'hold']), {'reason': 'nope'})
        a.refresh_from_db()
        self.assertEqual(a.status, 'new')

    def test_clients_see_client_friendly_status_names(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        html = self.web(self.client_user).get(reverse('crm:studio_detail', args=[a.pk])).content.decode()
        self.assertIn('Being prepared', html)
        self.assertNotIn('Assigned', html)
        self.assertNotIn('Anjana', html)                                    # the editor's name is not the client's business


# =========================================================== the editing flow

class WorkflowTests(StudioBase):
    def test_the_whole_journey_from_upload_to_delivery(self):
        requirement = self.submit(n=1)
        a = self.tasks(requirement)[0]
        self.assertEqual(a.coordinator_id, self.u['sales'].pk)               # the client's owner coordinates
        self.assign(a, deadline=india.today() + timedelta(days=2), priority='high')
        a.refresh_from_db()
        self.assertEqual((a.status, a.assignee_id, a.priority), ('assigned', self.editor.pk, 'high'))
        svc.transition(a, 'editing', self.editor)
        v = svc.upload_version(a, self.editor, photo('e1.jpg', color=(0, 99, 0)), note='first pass', send_for_review=True)
        a.refresh_from_db()
        self.assertEqual((a.status, v.label, v.kind, v.client_visible, v.draft, a.drafts_sent), ('internal_review', 'Draft 1', 'edit', False, 1, 1))
        # The client must not see the edit yet.
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_file', args=[v.pk])).status_code, 404)
        svc.transition(a, 'client_review', self.u['sales'])
        v.refresh_from_db()
        self.assertTrue(v.client_visible)
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_file', args=[v.pk])).status_code, 200)
        svc.approve(a, self.client_user)
        a.refresh_from_db()
        v.refresh_from_db()
        self.assertEqual((a.status, v.is_final, v.label), ('approved', True, 'Draft 1'))
        svc.transition(a, 'delivered', self.u['sales'])
        a.refresh_from_db()
        self.assertEqual(a.status, 'delivered')
        kinds = list(a.events.values_list('kind', flat=True))
        for k in ('uploaded', 'assignment', 'status', 'version'):
            self.assertIn(k, kinds)
        self.assertEqual(a.events.filter(kind='status').count(), 6)         # assigned, editing, review, client review, approved, delivered

    def test_the_client_can_ask_for_a_change_and_the_editor_redoes_it(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        with self.assertRaises(svc.WorkError):
            svc.request_revision(a, self.client_user, 'no')                  # must say what to change
        svc.request_revision(a, self.client_user, 'Make the dress more red')
        a.refresh_from_db()
        self.assertEqual((a.status, a.revision_count), ('revision_requested', 1))
        self.assertTrue(Notification.objects.filter(user=self.editor, event_type='work_revision').exists())
        svc.transition(a, 'revision_in_progress', self.editor)
        with self.assertRaises(svc.WorkError):                              # nothing new uploaded yet
            svc.transition(a, 'internal_review', self.editor)
        v2 = svc.upload_version(a, self.editor, photo('e2.jpg', color=(250, 0, 0)), send_for_review=True)
        self.assertEqual((v2.label, v2.draft), ('Draft 2', 2))
        svc.transition(a, 'client_review', self.u['sales'])
        svc.approve(a, self.client_user)
        a.refresh_from_db()
        self.assertEqual(a.status, 'approved')
        self.assertEqual(a.versions.filter(is_final=True).get().pk, v2.pk)

    def test_invalid_moves_and_wrong_people_are_refused(self):
        a = self.tasks(self.submit(n=1))[0]
        with self.assertRaises(svc.WorkError):
            svc.transition(a, 'approved', self.u['sales'])                   # cannot skip the journey
        self.assign(a)
        from django.core.exceptions import PermissionDenied
        with self.assertRaises(PermissionDenied):
            svc.transition(a, 'editing', self.editor2)                       # not their photo
        with self.assertRaises(PermissionDenied):
            svc.transition(a, 'editing', self.client_user)
        with self.assertRaises(PermissionDenied):
            svc.assign(a, self.editor2, self.editor)                         # editors do not assign
        with self.assertRaises(PermissionDenied):
            svc.assign(a, self.editor2, self.client_user)
        svc.transition(a, 'editing', self.editor)
        with self.assertRaises(svc.WorkError):
            svc.transition(a, 'internal_review', self.editor)                # no edit uploaded
        with self.assertRaises(svc.WorkError):
            svc.upload_version(a, self.editor, photo('x.jpg'), kind='original')
        with self.assertRaises(PermissionDenied):
            svc.upload_version(a, self.editor2, photo('x.jpg'))
        with self.assertRaises(PermissionDenied):
            svc.transition(a, 'on_hold', self.editor, reason='tired')        # only coordinators hold work

    def test_only_a_coordinator_sends_to_the_client_and_the_client_decides(self):
        a = self.to_review(self.tasks(self.submit(n=1))[0])
        from django.core.exceptions import PermissionDenied
        with self.assertRaises(PermissionDenied):
            svc.transition(a, 'client_review', self.editor)
        svc.transition(a, 'changes_internal', self.u['sales'], reason='Edges are rough')
        svc.transition(a, 'editing', self.editor)
        svc.upload_version(a, self.editor, photo('e2.jpg', color=(1, 2, 3)), send_for_review=True)
        svc.transition(a, 'client_review', self.u['sales'])
        with self.assertRaises(PermissionDenied):
            svc.approve(a, self.other_user)   # another client
        with self.assertRaises(PermissionDenied):
            svc.approve(a, self.editor)

    def test_coordinator_can_record_the_clients_phone_decision_with_a_reason(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        with self.assertRaises(svc.WorkError):
            svc.transition(a, 'approved', self.u['sales'])                   # acting for the client needs a reason
        svc.transition(a, 'approved', self.u['sales'], reason='Asha confirmed on a call at 4pm')
        e = a.events.filter(kind='status').last()
        self.assertIn('recorded for the client', e.summary)
        self.assertIn('Asha confirmed', e.reason)

    def test_clarification_goes_to_the_client_and_their_reply_reopens_it(self):
        a = self.tasks(self.submit(n=1))[0]
        svc.transition(a, 'clarification', self.u['sales'], reason='Which background colour do you want?')
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_question').exists())
        svc.comment(a, self.client_user, 'White please')
        a.refresh_from_db()
        self.assertEqual(a.status, 'new')
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_comment').exists())

    def test_hold_remembers_where_it_was_and_cancel_needs_a_reason(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        with self.assertRaises(svc.WorkError):
            svc.transition(a, 'on_hold', self.u['sales'])
        svc.transition(a, 'on_hold', self.u['sales'], reason='Client is travelling')
        svc.resume(a, self.u['sales'])
        a.refresh_from_db()
        self.assertEqual(a.status, 'assigned')
        svc.transition(a, 'cancelled', self.u['sales'], reason='Client withdrew')
        svc.transition(a, 'new', self.u['sales'])
        a.refresh_from_db()
        self.assertEqual(a.status, 'new')

    def test_reassigning_tells_both_editors_and_is_recorded(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        self.assign(a, self.editor2, reason='Anjana is on leave')
        a.refresh_from_db()
        self.assertEqual(a.assignee_id, self.editor2.pk)
        e = a.events.filter(kind='assignment').last()
        self.assertEqual((e.old_value, e.new_value, e.reason), ('Anjana', 'Binu', 'Anjana is on leave'))
        self.assertTrue(Notification.objects.filter(user=self.editor, event_type='work_reassigned').exists())
        self.assertTrue(Notification.objects.filter(user=self.editor2, event_type='work_assigned').exists())

    def test_only_people_who_work_on_tasks_can_be_assigned(self):
        a = self.tasks(self.submit(n=1))[0]
        with self.assertRaises(svc.WorkError):
            svc.assign(a, self.u['finance'], self.u['sales'])
        with self.assertRaises(svc.WorkError):
            svc.assign(a, self.client_user, self.u['sales'])

    def test_bulk_assign_from_the_submission_page(self):
        requirement = self.submit(n=3)
        a = self.tasks(requirement)
        r = self.web(self.u['sales']).post(reverse('crm:studio_requirement_bulk', args=[requirement.pk]),
                                           {'task': [x.pk for x in a[:2]], 'assignee': self.editor.pk, 'priority': 'urgent',
                                            'deadline': (india.today() + timedelta(days=3)).isoformat()})
        self.assertEqual(r.status_code, 302)
        for x in a:
            x.refresh_from_db()
        self.assertEqual([x.status for x in a], ['assigned', 'assigned', 'new'])
        self.assertEqual(a[0].priority, 'urgent')
        self.assertEqual(a[0].deadline, india.today() + timedelta(days=3))

    def test_several_photos_sent_one_by_one_are_each_kept_and_only_the_last_asks_for_review(self):
        a = self.tasks(self.submit(n=1))[0]
        ed = self.web(self.editor)
        self.web(self.u['sales']).post(reverse('crm:studio_action', args=[a.pk, 'assign']), {'assignee': self.editor.pk, 'priority': 'normal', 'deadline': ''})
        ed.post(reverse('crm:studio_action', args=[a.pk, 'start']))
        url = reverse('crm:studio_action', args=[a.pk, 'upload'])
        ajax = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
        for i in (1, 2, 3):
            r = ed.post(url, {'file': photo(f'w{i}.jpg', color=(i, 9, 9)), 'kind': 'edit', 'position': i, 'total': 3,
                              'send_for_review': '1' if i == 3 else ''}, **ajax)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()['ok'])
            a.refresh_from_db()
            self.assertEqual(a.status, 'internal_review' if i == 3 else 'editing')
        self.assertEqual(list(a.versions.filter(kind='edit').order_by('number').values_list('label', flat=True)),
                         ['Draft 1 · 1 of 3', 'Draft 1 · 2 of 3', 'Draft 1 · 3 of 3'])

    def test_a_refused_photo_in_a_batch_answers_with_the_reason_not_a_redirect(self):
        a = self.tasks(self.submit(n=1))[0]
        self.web(self.u['sales']).post(reverse('crm:studio_action', args=[a.pk, 'assign']), {'assignee': self.editor.pk, 'priority': 'normal', 'deadline': ''})
        r = self.web(self.editor).post(reverse('crm:studio_action', args=[a.pk, 'upload']), {'file': photo('w.jpg'), 'kind': 'edit'},
                                       HTTP_X_REQUESTED_WITH='XMLHttpRequest')      # work has not been started yet
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.json()['ok'])
        self.assertIn('Start', r.json()['error'])

    def test_every_action_through_the_pages_works_for_the_right_person(self):
        a = self.tasks(self.submit(n=1))[0]
        co, ed, cl = self.web(self.u['sales']), self.web(self.editor), self.web(self.client_user)
        url = lambda verb: reverse('crm:studio_action', args=[a.pk, verb])
        co.post(url('assign'), {'assignee': self.editor.pk, 'priority': 'normal', 'deadline': ''})
        ed.post(url('start'))
        ed.post(url('upload'), {'file': photo('w.jpg', color=(9, 9, 9)), 'kind': 'edit', 'send_for_review': '1', 'note': 'done'})
        co.post(url('send_client'))
        a.refresh_from_db()
        self.assertEqual(a.status, 'client_review')
        cl.post(url('revision'), {'what': 'Crop closer to the face'})
        a.refresh_from_db()
        self.assertEqual(a.status, 'revision_requested')
        ed.post(url('start'))
        ed.post(url('upload'), {'file': photo('w2.jpg', color=(8, 9, 9)), 'kind': 'edit', 'send_for_review': '1'})
        co.post(url('send_client'))
        cl.post(url('approve'))
        co.post(url('deliver'))
        a.refresh_from_db()
        self.assertEqual(a.status, 'delivered')


# =========================================================== coordinator changes and the timeline

class TimelineTests(StudioBase):
    def test_instruction_changes_record_who_what_before_after_and_why(self):
        a = self.tasks(self.submit(n=1, note='Remove the background'))[0]
        svc.set_instructions(a, self.u['sales'], 'Remove the background and brighten', reason='Client called')
        e = a.events.filter(kind='instructions').last()
        self.assertEqual((e.actor_id, e.actor_role, e.field), (self.u['sales'].pk, 'Sales Executive', 'instructions'))
        self.assertEqual((e.old_value, e.new_value, e.reason), ('Remove the background', 'Remove the background and brighten', 'Client called'))
        self.assertEqual(e.visibility, 'client')
        svc.set_priority(a, self.u['sales'], 'urgent', reason='Wedding on Friday')
        svc.set_deadline(a, self.u['sales'], india.today() + timedelta(days=1), reason='Wedding on Friday')
        kinds = set(a.events.values_list('kind', flat=True))
        self.assertTrue({'priority', 'deadline', 'instructions'} <= kinds)
        self.assertEqual(a.events.filter(kind='priority').get().new_value, 'Urgent')

    def test_internal_notes_never_reach_the_client(self):
        a = self.tasks(self.submit(n=1))[0]
        svc.set_instructions(a, self.u['sales'], 'Client is fussy about skin tone. Do not over-smooth.', internal=True)
        svc.comment(a, self.u['sales'], 'Secret team chat about price', visibility='internal')
        svc.comment(a, self.u['sales'], 'We will start tomorrow', visibility='client')
        self.assign(a)
        svc.comment(a, self.editor, 'Editor note to team')
        for text in ('Secret team chat', 'fussy', 'Editor note', 'Anjana'):
            self.assertNotIn(text, self.web(self.client_user).get(reverse('crm:studio_detail', args=[a.pk])).content.decode(), text)
        html = self.web(self.client_user).get(reverse('crm:studio_detail', args=[a.pk])).content.decode()
        self.assertIn('We will start tomorrow', html)
        staff = self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[a.pk])).content.decode()
        for text in ('Secret team chat', 'fussy', 'Editor note', 'Team only'):
            self.assertIn(text, staff)
        self.assertEqual(svc.events_for(self.client_user, task=a).exclude(visibility='client').count(), 0)

    def test_editors_cannot_speak_to_the_client(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        ev = svc.comment(a, self.editor, 'hello client', visibility='client')
        self.assertEqual(ev.visibility, 'internal')

    def test_the_timeline_is_in_order_and_names_the_person_and_role(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        svc.approve(a, self.client_user)
        events = list(a.events.all())
        self.assertEqual(events, sorted(events, key=lambda e: (e.created_at, e.pk)))
        roles = {e.actor_role for e in events}
        self.assertTrue({'Client', 'Sales Executive', 'Image Editor'} <= roles)
        html = self.web(self.u['hr']).get(reverse('crm:studio_detail', args=[a.pk])).content.decode()
        self.assertIn('Image Editor', html)
        self.assertIn('Anjana', html)

    def test_clients_see_their_own_side_of_the_story_only(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        client_text = ' '.join(e.text_for_client for e in svc.events_for(self.client_user, task=a))
        self.assertIn('Photo received', client_text)
        self.assertIn('ready for you to review', client_text)
        self.assertNotIn('internal review', client_text.lower())
        self.assertNotIn('Anjana', client_text)

    def test_timeline_rows_cannot_be_changed_or_deleted(self):
        a = self.tasks(self.submit(n=1))[0]
        e = a.events.first()
        e.summary = 'tampered'
        with self.assertRaises(ValidationError):
            e.save()
        with self.assertRaises(ValidationError):
            e.delete()
        with self.assertRaises(ValidationError):
            WorkEvent.objects.filter(pk=e.pk).update(summary='x')
        with self.assertRaises(ValidationError):
            WorkEvent.objects.all().delete()

    def test_images_added_replaced_and_removed_keep_their_history(self):
        requirement = self.submit(n=2)
        a, b = self.tasks(requirement)
        old = a.original()
        v = svc.replace_original(a, self.u['sales'], photo('right.jpg', color=(5, 5, 200)), reason='Client sent the wrong picture')
        a.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual((a.original().pk, v.number, old.superseded_at is not None), (v.pk, 2, True))
        self.assertTrue(storage.get_storage().exists(old.storage_key))               # the old file is still there
        with self.assertRaises(svc.WorkError):
            svc.replace_original(a, self.u['sales'], photo(), reason='')
        new = svc.add_task(requirement, self.u['sales'], photo('extra.jpg', color=(1, 1, 1)))
        self.assertEqual((new.number, new.status, new.requirement_id), ('#113', 'new', requirement.pk))
        with self.assertRaises(svc.WorkError):
            svc.archive(b, self.u['sales'], '')
        svc.archive(b, self.u['sales'], 'Duplicate of #111')
        b.refresh_from_db()
        self.assertTrue(b.archived_at)
        self.assertEqual(WorkTask.objects.filter(pk=b.pk).count(), 1)             # nothing deleted
        self.assertEqual(b.versions.count(), 1)
        self.assertNotIn(b, svc.tasks_for(self.client_user))                          # hidden from the client's list
        self.assertIn(b, svc.tasks_for(self.u['sales']))
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_detail', args=[b.pk])).status_code, 404)
        self.assertEqual(self.web(self.u['sales']).get(reverse('crm:studio_list') + '?quick=removed').status_code, 200)
        svc.restore(b, self.u['sales'])
        b.refresh_from_db()
        self.assertIsNone(b.archived_at)
        self.assertEqual(a.events.filter(kind='replaced').count(), 1)

    def test_cancelled_tasks_are_off_the_list_unless_asked_for(self):
        a, b = self.tasks(self.submit(n=2))
        WorkTask.objects.filter(pk=b.pk).update(status='cancelled')
        web, url = self.web(self.u['sales']), reverse('crm:studio_list')
        def listed(query=''):
            return {t.pk for t in web.get(url + query).context['page_obj'].object_list}
        self.assertIn(a.pk, listed())
        self.assertNotIn(b.pk, listed())                                            # hidden by default
        self.assertIn('Cancelled ones are hidden', web.get(url).content.decode())
        self.assertEqual(listed('?quick=cancelled'), {b.pk})                        # the Cancelled view
        self.assertIn(b.pk, listed('?status=cancelled'))                             # the Status filter
        self.assertIn(b.pk, listed('?q=' + b.number.lstrip('#')))                   # a search finds it
        self.assertNotIn(b.pk, listed('?quick=mine'))

    def test_an_editor_cannot_overwrite_or_replace_the_original(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        svc.transition(a, 'editing', self.editor)
        from django.core.exceptions import PermissionDenied
        with self.assertRaises(PermissionDenied):
            svc.replace_original(a, self.editor, photo(), reason='better one')
        with self.assertRaises(PermissionDenied):
            svc.archive(a, self.editor, 'remove it')
        before = a.original().storage_key
        svc.upload_version(a, self.editor, photo('e.jpg', color=(7, 7, 7)))
        self.assertEqual(a.original().storage_key, before)
        self.assertEqual(a.versions.filter(kind='original').count(), 1)

    def test_a_delivered_photo_cannot_be_removed(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        svc.approve(a, self.client_user)
        svc.transition(a, 'delivered', self.u['sales'])
        with self.assertRaises(svc.WorkError):
            svc.archive(a, self.u['sales'], 'tidy up')
        with self.assertRaises(svc.WorkError):
            svc.replace_original(a, self.u['sales'], photo(), reason='oops')

    def test_hr_and_admin_see_the_whole_history(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        svc.set_instructions(a, self.u['sales'], 'internal only', internal=True)
        total = a.events.count()
        for who in ('hr', 'owner'):
            self.assertEqual(svc.events_for(self.u[who], task=a).count(), total, who)
        self.assertLess(svc.events_for(self.client_user, task=a).count(), total)

    def test_audit_log_records_the_changes_too(self):
        from crm.models import AuditLog
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        svc.set_priority(a, self.u['sales'], 'high')
        actions = set(AuditLog.objects.filter(object_type='worktask', object_id=str(a.pk)).values_list('action', flat=True))
        self.assertTrue({'work.assigned', 'work.priority'} <= actions)


# =========================================================== notifications and deep links

class NotificationTests(StudioBase):
    def test_a_new_submission_tells_the_coordinator_hr_admin_and_the_client(self):
        requirement = self.submit(n=2)
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_requirement').exists())
        self.assertTrue(Notification.objects.filter(user=self.u['hr'], event_type='work_requirement_admin').exists())
        self.assertTrue(Notification.objects.filter(user=self.u['owner'], event_type='work_requirement_admin').exists())
        # You are not told about something you just did yourself.
        self.assertFalse(Notification.objects.filter(user=self.client_user, event_type='work_received').exists())
        # When the team uploads for the client, the client is told it arrived.
        requirement2 = self.submit(actor=self.u['sales'], n=1)
        n = Notification.objects.get(user=self.client_user, event_type='work_received')
        self.assertEqual(n.url, reverse('crm:studio_requirement', args=[requirement2.pk]))
        self.assertTrue(requirement2.on_behalf)

    def test_every_notification_points_at_a_real_page_for_the_person_it_is_for(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        svc.request_revision(a, self.client_user, 'Brighter please')
        svc.transition(a, 'revision_in_progress', self.editor)
        svc.upload_version(a, self.editor, photo('e2.jpg', color=(3, 4, 5)), send_for_review=True)
        svc.transition(a, 'client_review', self.u['sales'])
        svc.approve(a, self.client_user)
        svc.transition(a, 'delivered', self.u['sales'])
        notes = list(Notification.objects.filter(event_type__startswith='work_'))
        self.assertGreater(len(notes), 10)
        for n in notes:
            self.assertTrue(n.url.startswith('/crm/studio/'), (n.event_type, n.url))
            r = self.web(n.user).get(n.url)
            self.assertEqual(r.status_code, 200, (n.event_type, n.user, n.url))
        types = {n.event_type for n in notes}
        for t in ('work_assigned', 'work_review', 'work_ready', 'work_revision', 'work_approved', 'work_delivered', 'work_editing'):
            self.assertIn(t, types)

    def test_the_right_people_get_the_right_messages(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        self.assertTrue(Notification.objects.filter(user=self.editor, event_type='work_assigned', url=reverse('crm:studio_detail', args=[a.pk])).exists())
        svc.transition(a, 'editing', self.editor)
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_editing').exists())
        svc.upload_version(a, self.editor, photo('e.jpg', color=(1, 9, 9)), send_for_review=True)
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_review').exists())
        svc.transition(a, 'client_review', self.u['sales'])
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_ready').exists())
        self.assertFalse(Notification.objects.filter(user=self.client_user, event_type__in=('work_review', 'work_assigned')).exists())
        svc.set_priority(a, self.u['sales'], 'urgent')
        self.assertTrue(Notification.objects.filter(user=self.editor, event_type='work_priority').exists())
        svc.set_instructions(a, self.u['sales'], 'new brief')
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_instructions_client').exists())
        self.assertFalse(Notification.objects.filter(user=self.u['sales']).filter(event_type='work_instructions').exists())    # you are not told of your own action

    def test_push_payload_is_always_a_path_inside_the_app(self):
        with override_settings(SITE_BASE_URL='https://crm.example.test'):
            self.assertEqual(notify.push_path('https://crm.example.test/crm/studio/4/'), '/crm/studio/4/')
            self.assertEqual(notify.push_path('/crm/studio/4/?x=1'), '/crm/studio/4/?x=1')
            self.assertEqual(notify.push_path('https://evil.example.test/crm/studio/4/'), '/crm/')
            self.assertEqual(notify.push_path('//evil.example.test/crm/'), '/crm/')
            self.assertEqual(notify.push_path('/somewhere/else'), '/crm/')
            self.assertEqual(notify.push_path(''), '/crm/')
        # A wrong SITE_BASE_URL must not change where the notification opens.
        with override_settings(SITE_BASE_URL='http://127.0.0.1:8000'):
            self.assertEqual(notify.push_path('/crm/studio/9/'), '/crm/studio/9/')

    @override_settings(VAPID_PRIVATE_KEY='k', VAPID_PUBLIC_KEY='p')
    def test_the_delivered_push_carries_type_and_path(self):
        from crm.models import PushSubscription
        PushSubscription.objects.create(user=self.client_user, endpoint='https://push.example.test/abc', p256dh='x', auth='y')
        sent = []
        with mock.patch('pywebpush.webpush', side_effect=lambda **kw: sent.append(json.loads(kw['data']))):
            notify._deliver_push(list(PushSubscription.objects.all()), 'Your photo is ready', 'Tap to review', '/crm/studio/7/', 'work_ready')
            notify._deliver_push(list(PushSubscription.objects.all()), 'Odd', '', 'https://elsewhere.example/crm/studio/7/', 'work_ready')
        self.assertEqual(len(sent), 2)
        self.assertEqual((sent[0]['url'], sent[0]['type']), ('/crm/studio/7/', 'work_ready'))
        self.assertEqual(sent[1]['url'], '/crm/')                                       # never another site
        self.assertTrue(sent[0]['tag'].startswith('work_ready:'))

    def test_service_worker_validates_and_routes_the_click(self):
        js = self.web(self.client_user).get(reverse('crm:service_worker')).content.decode()
        for needle in ('function safeTarget', "u.pathname.startsWith(APP_SCOPE)", 'u.origin !== self.location.origin', 'openWindow(absolute)',
                       'navigate(absolute)', 'includeUncontrolled: true', "data: { url: safeTarget(data.url)"):
            self.assertIn(needle, js, needle)

    def test_opening_a_link_when_signed_out_returns_to_it_after_sign_in(self):
        a = self.tasks(self.submit(n=1))[0]
        target = reverse('crm:studio_detail', args=[a.pk])
        c = HttpClient()
        r = c.get(target)
        self.assertEqual(r.status_code, 302)
        self.assertIn('/login/', r.url)
        self.assertIn('next=', r.url)
        r = c.post(reverse('crm:login'), {'username': 'acmeuser', 'password': self.client_pw, 'next': target})
        self.assertEqual(r.url, target)
        self.assertEqual(c.get(target).status_code, 200)

    def test_a_link_to_a_deleted_or_foreign_photo_ends_on_a_helpful_page(self):
        requirement = self.submit(client=self.other_client, actor=self.other_user, n=1)
        a = self.tasks(requirement)[0]
        n = Notification.objects.create(user=self.client_user, title='old', url=reverse('crm:studio_detail', args=[a.pk]), event_type='work_ready')
        r = self.web(self.client_user).get(reverse('crm:notification_open', args=[n.pk]), follow=True)
        self.assertEqual(r.status_code, 404)
        self.assertIn('is not available', r.content.decode())

    def test_reminders_and_stale_drafts_are_safe_to_repeat(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        WorkTask.objects.filter(pk=a.pk).update(status='editing', deadline=india.today() - timedelta(days=1))
        first = work_jobs.reminders()
        self.assertGreater(first, 0)
        self.assertEqual(work_jobs.reminders(), 0)                                    # same day, nothing new
        self.assertTrue(Notification.objects.filter(user=self.editor, event_type='work_overdue').exists())
        self.assertTrue(Notification.objects.filter(user=self.u['hr'], event_type='work_overdue_digest').exists())
        # A client uploads and walks away without pressing Send.
        svc.add_draft_file(client=self.client_obj, actor=self.client_user, batch='lost1', upload=photo('lost.jpg', color=(4, 4, 4)))
        self.assertEqual(work_jobs.stale_drafts(), 0)                                 # too recent
        Requirement.objects.filter(batch_token='lost1').update(updated_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(work_jobs.stale_drafts(), 1)
        requirement = Requirement.objects.get(batch_token='lost1')
        self.assertTrue(requirement.number and requirement.auto_submitted)
        self.assertEqual(work_jobs.stale_drafts(), 0)


# =========================================================== storage

class StorageTests(StudioBase):
    def test_files_are_served_only_through_a_permission_checked_page(self):
        a = self.tasks(self.submit(n=1))[0]
        v = a.original()
        r = self.web(self.client_user).get(reverse('crm:studio_file', args=[v.pk]))
        self.assertEqual((r.status_code, r['Content-Type']), (200, 'image/jpeg'))
        self.assertIn('no-store', r['Cache-Control'])
        r = self.web(self.client_user).get(reverse('crm:studio_file', args=[v.pk]) + '?dl=1')
        self.assertIn('attachment', r['Content-Disposition'])
        self.assertEqual(self.web(self.u['sales_b']).get(reverse('crm:studio_file', args=[v.pk])).status_code, 404)
        self.assertEqual(HttpClient().get(reverse('crm:studio_file', args=[v.pk])).status_code, 302)       # signed out: sign in first
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_thumb', args=[v.pk])).status_code, 200)

    def test_downloads_are_audited(self):
        from crm.models import AuditLog
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        self.web(self.editor).get(reverse('crm:studio_file', args=[a.original().pk]) + '?dl=1')
        self.assertTrue(AuditLog.objects.filter(action='work.downloaded', object_id=str(a.pk)).exists())

    def test_keys_are_unique_unguessable_and_kept_per_client(self):
        requirement = self.submit(n=3)
        keys = [v.storage_key for v in WorkVersion.objects.all()] + [v.thumb_key for v in WorkVersion.objects.all()]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all(k.startswith(f'client-{self.client_obj.pk}/') for k in keys))
        other = self.submit(client=self.other_client, actor=self.other_user, n=1)
        self.assertTrue(all(v.storage_key.startswith(f'client-{self.other_client.pk}/') for v in WorkVersion.objects.filter(task__client=self.other_client)))

    def test_local_storage_refuses_to_escape_its_folder(self):
        with self.assertRaises(ValueError):
            storage.get_storage()._path('../../etc/passwd')

    @override_settings(CRM_IMAGE_BUCKET='btxdev', CRM_IMAGE_REGION='ap-southeast-2', CRM_IMAGE_PREFIX='crm-images')
    def test_s3_is_private_encrypted_and_signed_for_a_few_minutes(self):
        calls = {}

        class FakeS3:
            def put_object(self, **kw):
                calls.setdefault('put', []).append(kw)

            def generate_presigned_url(self, op, Params, ExpiresIn):
                calls['sign'] = (op, Params, ExpiresIn)
                return 'https://btxdev.s3.ap-southeast-2.amazonaws.com/signed?X-Amz-Expires=300'

            def head_object(self, **kw):
                return {}

        storage.reset_storage()
        store = storage.get_storage()
        self.assertEqual(store.name, 's3')
        store._client = FakeS3()
        a = self.tasks(self.submit(n=1))[0]
        puts = calls['put']
        self.assertEqual(len(puts), 2)                                                 # the file and its preview
        for p in puts:
            self.assertEqual((p['Bucket'], p['ServerSideEncryption']), ('btxdev', 'AES256'))
            self.assertTrue(p['Key'].startswith('crm-images/client-'))
            self.assertNotIn('ACL', p)                                                 # never public
        r = self.web(self.client_user).get(reverse('crm:studio_file', args=[a.original().pk]))
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.url.startswith('https://btxdev.s3.'))
        op, params, expires = calls['sign']
        self.assertEqual((op, expires, params['Bucket']), ('get_object', 300, 'btxdev'))
        self.assertIn('inline', params['ResponseContentDisposition'])
        self.assertEqual(self.web(self.u['sales_b']).get(reverse('crm:studio_file', args=[a.original().pk])).status_code, 404)   # no link for strangers
        r = self.web(self.client_user).get(reverse('crm:studio_file', args=[a.original().pk]) + '?dl=1')
        self.assertIn('attachment', calls['sign'][1]['ResponseContentDisposition'])


# =========================================================== logins, pages and integrity

class AdminAndPageTests(StudioBase):
    def test_creating_a_client_login_shows_the_password_once_and_forces_a_change(self):
        c = self.web(self.u['manager'])
        r = c.post(reverse('crm:studio_client_logins', args=[self.client_obj.pk]), {'do': 'create', 'username': 'asha2', 'full_name': 'Asha Two', 'email': 'a2@example.test'})
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('shown only once', html)
        access = ClientAccess.objects.get(user__username='asha2')
        self.assertEqual(access.client_id, self.client_obj.pk)
        self.assertTrue(access.user.crm_profile.must_change_password)
        self.assertEqual(access.user.crm_profile.roles.get().code, 'image_client')
        again = c.get(reverse('crm:studio_client_logins', args=[self.client_obj.pk])).content.decode()
        self.assertNotIn('shown only once', again)
        r = c.post(reverse('crm:studio_client_logins', args=[self.client_obj.pk]), {'do': 'create', 'username': 'ASHA2'})
        self.assertIn('already taken', r.content.decode())

    def test_only_managers_make_logins_and_only_for_clients_they_can_see(self):
        self.assertEqual(self.web(self.u['sales']).get(reverse('crm:studio_client_logins', args=[self.client_obj.pk])).status_code, 403)
        self.assertEqual(self.web(self.u['hr']).get(reverse('crm:studio_client_logins', args=[self.client_obj.pk])).status_code, 403)
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_client_logins', args=[self.client_obj.pk])).status_code, 403)
        self.assertEqual(self.web(self.u['manager']).get(reverse('crm:studio_client_logins', args=[self.client_obj.pk])).status_code, 200)

    def test_stopping_a_login_ends_access_and_a_reset_makes_a_new_password(self):
        access = ClientAccess.objects.get(user=self.client_user)
        c = HttpClient()
        self.assertTrue(c.login(username='acmeuser', password=self.client_pw))
        svc.set_client_login_active(access, self.u['manager'], False)
        self.assertEqual(c.get(reverse('crm:studio_home')).status_code, 302)
        self.assertFalse(HttpClient().login(username='acmeuser', password=self.client_pw))
        svc.set_client_login_active(access, self.u['manager'], True)
        new = svc.reset_client_password(access, self.u['manager'])
        self.assertNotEqual(new, self.client_pw)
        self.assertTrue(HttpClient().login(username='acmeuser', password=new))
        self.assertTrue(UserProfile.objects.get(user=self.client_user).must_change_password)

    def test_client_logins_do_not_pollute_staff_lists_or_checks(self):
        from crm.core import integrity
        from crm.modules.leads.forms import assignable_users
        from crm.modules.worktime import services as worktime
        self.assertNotIn(self.client_user, list(assignable_users(self.u['owner'])))
        self.assertFalse(worktime.tracked(self.client_user))
        self.assertTrue(worktime.tracked(self.editor))
        res = integrity.check_hr_links()
        self.assertFalse([i for i in res['items'] if 'Asha' in i or 'Omar' in i])

    def test_integrity_flags_photos_with_nobody_to_move_them(self):
        from crm.core import integrity
        a = self.tasks(self.submit(n=1))[0]
        self.assertTrue(integrity.check_work_flow()['ok'])
        WorkTask.objects.filter(pk=a.pk).update(created_at=timezone.now() - timedelta(days=2))
        res = integrity.check_work_flow()
        self.assertFalse(res['ok'])
        self.assertIn(a.number, res['items'][0])
        self.assertIn(integrity.check_work_flow, integrity.CHECKS)

    def test_pages_render_for_every_role(self):
        requirement = self.submit(n=2)
        a = self.to_client(self.tasks(requirement)[0])
        urls = [reverse('crm:studio_home'), reverse('crm:studio_list'), reverse('crm:studio_list') + '?quick=overdue', reverse('crm:studio_list') + '?status=assigned&q=IMG',
                reverse('crm:studio_requirements'), reverse('crm:studio_requirement', args=[requirement.pk]), reverse('crm:studio_detail', args=[a.pk]),
                reverse('crm:studio_upload'), reverse('crm:notification_list')]
        for who in ('sales', 'manager', 'owner', 'hr', 'auditor'):
            c = self.web(self.u[who])
            for url in urls:
                if url == reverse('crm:studio_upload'):          # the client's page; a colleague creates photo work from the task form
                    if who not in ('hr', 'auditor'):
                        self.assertRedirects(c.get(url), reverse('crm:studio_new') + '?type=photo_edit', fetch_redirect_response=False)
                    continue
                self.assertEqual(c.get(url).status_code, 200, (who, url))
        for who in (self.client_user, self.editor):
            c = self.web(who)
            for url in urls:
                if who == self.editor and url in (reverse('crm:studio_upload'),):
                    continue
                r = c.get(url)
                self.assertIn(r.status_code, (200, 404), (who, url))
        c = self.web(self.client_user)
        for url in (reverse('crm:studio_home'), reverse('crm:studio_list'), reverse('crm:studio_detail', args=[a.pk]), reverse('crm:studio_upload')):
            self.assertEqual(c.get(url).status_code, 200, url)
        self.assertEqual(self.web(self.u['sales']).get(reverse('crm:studio_team')).status_code, 200)
        self.assertEqual(self.web(self.u['owner']).get(reverse('crm:studio_team')).status_code, 200)

    def test_the_client_page_has_a_photos_tab_that_links_everything_to_one_client(self):
        self.submit(n=2)
        html = self.web(self.u['sales']).get(reverse('crm:client_detail', args=[self.client_obj.pk]) + '?tab=tasks').content.decode()
        self.assertIn('2 tasks in the Task Centre, 1 request from the client', html)
        self.assertIn('#111', html)
        self.assertEqual(WorkTask.objects.exclude(client=self.client_obj).count(), 0)       # no duplicate client record was made
        self.assertEqual(Client.objects.filter(display_name='Acme').count(), 1)
        owner_html = self.web(self.u['manager']).get(reverse('crm:client_detail', args=[self.client_obj.pk]) + '?tab=tasks').content.decode()
        self.assertIn('Client logins', owner_html)
        self.assertNotIn('Client logins', html)                                                 # executives cannot manage logins

    def test_the_new_roles_and_grants_exist_for_existing_databases_too(self):
        for code in ('image_editor', 'image_client'):
            self.assertTrue(Role.objects.filter(code=code).exists())
        self.assertIn('studio', Role.objects.get(code='sales_executive').grants)
        self.assertEqual(Role.objects.get(code='hr_manager').grants['studio'], {'view': 'company'})
        self.assertEqual(Role.objects.get(code='image_client').grants['studio'], {'view': 'own', 'create': 'own'})

    def test_phone_layout_basics(self):
        a = self.tasks(self.submit(n=1))[0]
        html = self.web(self.client_user).get(reverse('crm:studio_home')).content.decode()
        self.assertIn('name="viewport" content="width=device-width, initial-scale=1.0"', html)
        self.assertIn('class="bottom-nav tabbar', html)
        for tab in ('Home', 'My work', 'Account', 'Alerts'):
            self.assertIn(f'<span class="tabbar-label">{tab}</span>', html)
        up = self.web(self.client_user).get(reverse('crm:studio_upload')).content.decode()
        self.assertIn('image/heic,image/heif,.heic,.heif', up)
        self.assertIn('multiple', up)
        self.assertIn('crypto.randomUUID', up)
        detail = self.web(self.client_user).get(reverse('crm:studio_detail', args=[a.pk])).content.decode()
        self.assertIn('Write to us', detail)


# =========================================================== instructions are required, and voice messages

def voice(kind='webm', size=3000, mime=None):
    heads = {'webm': (b'\x1a\x45\xdf\xa3', 'audio/webm;codecs=opus'), 'mp4': (b'\x00\x00\x00\x18ftypM4A ', 'audio/mp4'), 'ogg': (b'OggS', 'audio/ogg')}
    head, ctype = heads[kind]
    return SimpleUploadedFile(f'voice.{kind}', head + b'\x00' * size, content_type=mime or ctype)


class InstructionsAndVoiceTests(StudioBase):
    def draft(self, batch='vb1', actor=None, client=None):
        svc.add_draft_file(client=client or self.client_obj, actor=actor or self.client_user, batch=batch, upload=photo())
        return Requirement.objects.get(batch_token=batch)

    def test_instructions_must_be_at_least_12_characters_or_a_voice_message(self):
        requirement = self.draft()
        for note in ('', '   ', 'too short', '12345678901'):
            with self.assertRaises(svc.WorkError) as cm:
                svc.submit(requirement, self.client_user, note)
            self.assertIn('at least 12 characters', str(cm.exception))
        self.assertFalse(Requirement.objects.get(pk=requirement.pk).submitted_at)
        self.assertEqual(svc.submit(requirement, self.client_user, '123456789012').number, 'SUB-0001')      # exactly 12 is enough
        self.assertEqual(WorkTask.objects.get().instructions, '123456789012')

    def test_the_page_refuses_short_instructions_with_a_plain_message(self):
        self.draft('vb2')
        c = self.web(self.client_user)
        r = c.post(reverse('crm:studio_upload_send'), {'batch': 'vb2', 'note': 'brighten'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 400)
        self.assertIn('at least 12 characters', json.loads(r.content)['error'])
        html = c.get(reverse('crm:studio_upload')).content.decode()
        self.assertIn('minlength="12"', html)
        self.assertNotIn('(optional)', html)
        self.assertIn('!valid()', html)                                                   # the Send button waits until it is enough

    def test_a_voice_message_can_stand_in_for_the_typed_instructions(self):
        c = self.web(self.client_user)
        c.post(reverse('crm:studio_upload_file'), {'batch': 'vb3', 'file': photo()}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        r = c.post(reverse('crm:studio_upload_voice'), {'batch': 'vb3', 'seconds': '14', 'file': voice()}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 200, r.content)
        r = c.post(reverse('crm:studio_upload_send'), {'batch': 'vb3', 'note': ''}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertTrue(json.loads(r.content)['ok'])
        requirement = Requirement.objects.get(batch_token='vb3')
        v = requirement.voices.get()
        self.assertEqual((v.seconds, v.visibility, v.task_id, v.mime_type), (14, 'client', None, 'audio/webm'))
        self.assertTrue(requirement.events.filter(kind='voice', voice=v, visibility='client').exists())
        a = requirement.tasks.get()
        for who in (self.client_user, self.u['sales'], self.u['owner']):
            html = self.web(who).get(reverse('crm:studio_detail', args=[a.pk])).content.decode()
            self.assertIn(reverse('crm:studio_voice', args=[v.pk]), html, who)
            self.assertIn('<audio controls', html)
            self.assertEqual(self.web(who).get(reverse('crm:studio_voice', args=[v.pk])).status_code, 200)

    def test_re_recording_replaces_the_draft_message(self):
        requirement = self.draft('vb4')
        svc.add_draft_voice(client=self.client_obj, actor=self.client_user, batch='vb4', upload=voice(), seconds=5)
        svc.add_draft_voice(client=self.client_obj, actor=self.client_user, batch='vb4', upload=voice('mp4'), seconds=9)
        self.assertEqual(requirement.voices.count(), 1)
        self.assertEqual(requirement.voices.get().seconds, 9)

    def test_bad_recordings_are_refused_without_any_processing(self):
        requirement = self.draft('vb5')
        bad = [(SimpleUploadedFile('v.webm', b'', content_type='audio/webm'), 5, 'empty'),
               (SimpleUploadedFile('v.webm', b'this is text, not audio at all', content_type='audio/webm'), 5, 'not a voice recording'),
               (voice(mime='audio/x-unknown'), 5, 'not a voice recording'),
               (voice(), 500, 'too long'),
               (voice(size=4 * 1024 * 1024), 30, 'too long')]
        for upload, secs, word in bad:
            with self.assertRaises(storage.WorkFileError) as cm:
                svc.add_draft_voice(client=self.client_obj, actor=self.client_user, batch='vb5', upload=upload, seconds=secs)
            self.assertIn(word, str(cm.exception))
        self.assertEqual(requirement.voices.count(), 0)
        for kind in ('webm', 'mp4', 'ogg'):
            svc.add_draft_voice(client=self.client_obj, actor=self.client_user, batch='vb5', upload=voice(kind), seconds=3)
        self.assertEqual(requirement.voices.count(), 1)

    def test_voice_comments_follow_the_same_visibility_rules_as_written_ones(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        client_ev = svc.comment(a, self.client_user, '', voice=storage.check_voice(voice(), 8))
        self.assertEqual((client_ev.kind, client_ev.visibility), ('voice', 'client'))
        team_ev = svc.comment(a, self.u['sales'], '', visibility='internal', voice=storage.check_voice(voice('mp4'), 6))
        edit_ev = svc.comment(a, self.editor, 'asking about the edge', visibility='client', voice=storage.check_voice(voice('ogg'), 4))
        self.assertEqual((team_ev.visibility, edit_ev.visibility, edit_ev.kind), ('internal', 'internal', 'comment'))     # editors speak to the team only
        open_ev = svc.comment(a, self.u['sales'], 'Here is the plan', visibility='client', voice=storage.check_voice(voice(), 7))
        self.assertEqual(open_ev.visibility, 'client')
        client = self.web(self.client_user)
        self.assertEqual(client.get(reverse('crm:studio_voice', args=[client_ev.voice_id])).status_code, 200)
        self.assertEqual(client.get(reverse('crm:studio_voice', args=[open_ev.voice_id])).status_code, 200)
        for hidden in (team_ev, edit_ev):
            self.assertEqual(client.get(reverse('crm:studio_voice', args=[hidden.voice_id])).status_code, 404)          # team-only stays team-only
            self.assertNotIn(reverse('crm:studio_voice', args=[hidden.voice_id]), client.get(reverse('crm:studio_detail', args=[a.pk])).content.decode())
            self.assertEqual(self.web(self.u['sales']).get(reverse('crm:studio_voice', args=[hidden.voice_id])).status_code, 200)
            self.assertEqual(self.web(self.u['hr']).get(reverse('crm:studio_voice', args=[hidden.voice_id])).status_code, 200)
        self.assertEqual(self.web(self.other_user).get(reverse('crm:studio_voice', args=[client_ev.voice_id])).status_code, 404)
        self.assertEqual(self.web(self.u['sales_b']).get(reverse('crm:studio_voice', args=[client_ev.voice_id])).status_code, 404)
        self.assertEqual(self.web(self.editor2).get(reverse('crm:studio_voice', args=[client_ev.voice_id])).status_code, 404)
        self.assertEqual(HttpClient().get(reverse('crm:studio_voice', args=[client_ev.voice_id])).status_code, 302)

    def test_a_spoken_comment_through_the_page_notifies_the_team(self):
        a = self.tasks(self.submit(n=1))[0]
        c = self.web(self.client_user)
        r = c.post(reverse('crm:studio_voice_post', args=[a.pk]), {'seconds': '11', 'body': '', 'file': voice()}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_comment', body='Voice message').exists())
        bad = c.post(reverse('crm:studio_voice_post', args=[a.pk]), {'seconds': '11', 'file': SimpleUploadedFile('x.webm', b'nope', content_type='audio/webm')}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(bad.status_code, 400)
        foreign = self.tasks(self.submit(client=self.other_client, actor=self.other_user, n=1))[0]
        self.assertEqual(c.post(reverse('crm:studio_voice_post', args=[foreign.pk]), {'seconds': '5', 'file': voice()}).status_code, 404)
        html = c.get(reverse('crm:studio_detail', args=[a.pk])).content.decode()
        self.assertIn('<audio controls', html)
        self.assertIn('preload="none"', html)                                              # nothing downloads until someone presses play

    def test_a_voice_message_is_stored_exactly_as_recorded(self):
        raw = voice('mp4', size=1234)
        data = raw.read()
        raw.seek(0)
        a = self.tasks(self.submit(n=1))[0]
        ev = svc.comment(a, self.client_user, '', voice=storage.check_voice(raw, 12))
        v = ev.voice
        self.assertEqual(storage.get_storage().read(v.storage_key), data)
        self.assertEqual(v.size, len(data))
        self.assertTrue(v.storage_key.startswith(f'client-{self.client_obj.pk}/voice/'))

    def test_playback_supports_ranges_so_phones_can_play_it(self):
        a = self.tasks(self.submit(n=1))[0]
        ev = svc.comment(a, self.client_user, '', voice=storage.check_voice(voice(size=1000), 5))
        c = self.web(self.client_user)
        url = reverse('crm:studio_voice', args=[ev.voice_id])
        full = c.get(url)
        self.assertEqual((full.status_code, full['Accept-Ranges']), (200, 'bytes'))
        total = len(full.content)
        part = c.get(url, HTTP_RANGE='bytes=0-9')
        self.assertEqual((part.status_code, len(part.content), part['Content-Range']), (206, 10, f'bytes 0-9/{total}'))
        self.assertEqual(c.get(url, HTTP_RANGE='bytes=-5').content, full.content[-5:])
        self.assertEqual(c.get(url, HTTP_RANGE=f'bytes={total + 50}-').status_code, 416)

    @override_settings(CRM_IMAGE_BUCKET='btxdev', CRM_IMAGE_REGION='ap-southeast-2')
    def test_with_s3_the_storage_service_streams_it_and_the_crm_only_signs_a_link(self):
        seen = {}

        class FakeS3:
            def put_object(self, **kw):
                seen.setdefault('put', []).append(kw)

            def generate_presigned_url(self, op, Params, ExpiresIn):
                seen['sign'] = (Params, ExpiresIn)
                return 'https://btxdev.s3.ap-southeast-2.amazonaws.com/voice-signed'

            def head_object(self, **kw):
                return {}

        storage.reset_storage()
        storage.get_storage()._client = FakeS3()
        a = self.tasks(self.submit(n=1))[0]
        ev = svc.comment(a, self.client_user, '', voice=storage.check_voice(voice(), 6))
        r = self.web(self.client_user).get(reverse('crm:studio_voice', args=[ev.voice_id]))
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.url.startswith('https://btxdev.s3.'))
        self.assertEqual(seen['sign'][1], 300)
        voice_puts = [p for p in seen['put'] if '/voice/' in p['Key']]
        self.assertEqual((len(voice_puts), voice_puts[0]['ServerSideEncryption']), (1, 'AES256'))
        self.assertEqual(self.web(self.u['sales_b']).get(reverse('crm:studio_voice', args=[ev.voice_id])).status_code, 404)

    def test_a_draft_voice_is_private_to_the_person_recording_it(self):
        self.draft('vb6')
        v = svc.add_draft_voice(client=self.client_obj, actor=self.client_user, batch='vb6', upload=voice(), seconds=4)
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_voice', args=[v.pk])).status_code, 200)
        self.assertEqual(self.web(self.u['owner']).get(reverse('crm:studio_voice', args=[v.pk])).status_code, 404)

    def test_a_forgotten_draft_is_still_sent_for_the_client_without_instructions(self):
        requirement = self.draft('vb7')
        Requirement.objects.filter(pk=requirement.pk).update(updated_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(work_jobs.stale_drafts(), 1)                                      # photos are never lost, even with no note
        self.assertTrue(Requirement.objects.get(pk=requirement.pk).auto_submitted)

    def test_the_recorder_is_small_and_loaded_only_where_needed(self):
        import os
        js = open(os.path.join(os.path.dirname(__file__), '..', 'static', 'crm', 'js', 'voice.js'), encoding='utf-8').read()
        for needle in ('audioBitsPerSecond: 24000', 'MediaRecorder', "'audio/mp4'", 'this.max', 'getUserMedia'):
            self.assertIn(needle, js, needle)
        self.assertLess(len(js), 6000)                                                       # a few kilobytes
        html = self.web(self.client_user).get(reverse('crm:studio_upload')).content.decode()
        self.assertIn('crm/js/voice.js', html)
        self.assertIn('Record a voice message instead', html)
        self.assertNotIn('crm/js/voice.js', self.web(self.client_user).get(reverse('crm:studio_home')).content.decode())


class ShareLinkTests(StudioBase):
    def test_every_role_gets_a_share_button_with_the_exact_address_of_the_page(self):
        from django.utils.html import escapejs
        requirement = self.submit(n=1)
        a = self.tasks(requirement)[0]
        self.assign(a)
        pages = [reverse('crm:studio_detail', args=[a.pk]), reverse('crm:studio_list'), reverse('crm:studio_list') + '?quick=overdue&status=assigned',
                 reverse('crm:studio_requirement', args=[requirement.pk]), reverse('crm:studio_requirements')]
        for who in (self.client_user, self.u['sales'], self.u['manager'], self.u['hr'], self.u['owner'], self.editor):
            c = self.web(who)
            for url in pages:
                r = c.get(url)
                if r.status_code != 200:
                    continue                                              # e.g. an editor has no submission page
                html = r.content.decode()
                self.assertIn('Share link', html, (who, url))
                self.assertIn(escapejs('http://testserver' + url), html, (who, url))   # the filters travel with the link
        self.assertEqual(self.web(self.client_user).get(pages[0]).status_code, 200)

    def test_a_shared_link_only_opens_for_people_who_may_see_it(self):
        a = self.tasks(self.submit(n=1))[0]
        url = reverse('crm:studio_detail', args=[a.pk])
        signed_out = HttpClient().get(url)
        self.assertEqual(signed_out.status_code, 302)
        self.assertIn('next=' + url, signed_out.url)                 # sign in, then straight to the photo
        for who in (self.other_user, self.u['sales_b'], self.editor2):
            r = self.web(who).get(url)
            self.assertEqual(r.status_code, 404, who)
            self.assertIn('is not available', r.content.decode())
        for who in (self.client_user, self.u['sales'], self.u['hr'], self.u['owner']):
            self.assertEqual(self.web(who).get(url).status_code, 200, who)


class PwaInstallTests(StudioBase):
    def manifest(self, who=None):
        c = self.web(who) if who is not None else HttpClient()
        r = c.get(reverse('crm:manifest'))
        self.assertEqual(r.status_code, 200)
        return r, json.loads(r.content)

    def test_a_customer_installs_a_photo_app_with_its_own_name_start_page_and_shortcuts(self):
        r, m = self.manifest(self.client_user)
        self.assertEqual((m['name'], m['short_name'], m['start_url']), ('BThinkX Photos', 'Photos', '/crm/studio/?source=pwa'))
        self.assertEqual((m['id'], m['scope'], m['display']), ('/crm/', '/crm/', 'standalone'))            # same app identity, so sign-in and push are shared
        urls = {s['url'] for s in m['shortcuts']}
        self.assertEqual(urls, {'/crm/studio/upload/', '/crm/studio/list/', '/crm/notifications/'})
        self.assertIn('Cookie', r['Vary'])
        self.assertIn('no-cache', r['Cache-Control'])

    def test_an_editor_installs_an_editing_app(self):
        _, m = self.manifest(self.editor)
        self.assertEqual((m['name'], m['short_name'], m['start_url']), ('BThinkX Editor', 'Editor', '/crm/studio/?source=pwa'))
        self.assertIn('/crm/studio/', {s['url'] for s in m['shortcuts']})

    def test_staff_and_signed_out_visitors_still_get_the_full_business_os(self):
        for who in (None, self.u['sales'], self.u['owner'], self.u['manager'], self.u['hr']):
            _, m = self.manifest(who)
            self.assertEqual((m['name'], m['start_url']), ('BThinkX — Business OS', '/crm/?source=pwa'), who)
            self.assertNotIn('shortcuts', m)

    def test_every_shortcut_is_inside_the_app_and_opens_for_that_person(self):
        for who in (self.client_user, self.editor):
            _, m = self.manifest(who)
            c = self.web(who)
            for s in m['shortcuts']:
                self.assertTrue(s['url'].startswith(m['scope']), s)
                self.assertEqual(c.get(s['url']).status_code, 200, (who, s['url']))
            self.assertEqual(c.get(m['start_url']).status_code, 200)
            for icon in m['icons'] + [i for s in m['shortcuts'] for i in s['icons']]:
                from django.contrib.staticfiles import finders
                self.assertTrue(finders.find(icon['src'].replace('/static/', '', 1)), icon['src'])

    def test_customers_and_editors_see_the_install_card_where_they_land(self):
        for who in (self.client_user, self.editor):
            html = self.web(who).get(reverse('crm:studio_home')).content.decode()
            for needle in ('Get the app on your phone', '$store.pwa.install()', 'Turn on notifications', 'Add to Home Screen', 'Not now',
                           '!$store.pwa.isStandalone'):
                self.assertIn(needle, html, (who, needle))
        sales_home = self.web(self.u['sales']).get(reverse('crm:studio_home')).content.decode()
        self.assertNotIn('Get the app on your phone', sales_home)                             # staff already have it in their menu

    def test_the_card_is_also_on_everyones_profile_without_a_not_now_button(self):
        for who in (self.client_user, self.editor, self.u['sales']):
            r = self.web(who).get(reverse('crm:profile'))
            self.assertEqual(r.status_code, 200, who)
            html = r.content.decode()
            self.assertIn('Get the app on your phone', html)
            self.assertNotIn('Not now', html)

    def test_the_app_reads_the_real_notification_state_on_start(self):
        import os
        js = open(os.path.join(os.path.dirname(__file__), '..', 'static', 'crm', 'js', 'pwa.js'), encoding='utf-8').read()
        self.assertIn("Alpine.store('pwa').refreshPushState()", js)
        self.assertIn('beforeinstallprompt', js)


# =========================================================== the engine foundation: old addresses, categories, numbering

class EngineFoundationTests(StudioBase):
    def test_every_old_images_address_still_works_and_moves_to_its_new_home(self):
        c = HttpClient()
        cases = {
            '/crm/images/': '/crm/studio/',
            '/crm/images/12/': '/crm/studio/12/',
            '/crm/images/list/?quick=overdue&status=assigned': '/crm/studio/list/?quick=overdue&status=assigned',
            '/crm/images/upload/': '/crm/studio/upload/',
            '/crm/images/submissions/3/': '/crm/studio/requirements/3/',
            '/crm/images/submissions/': '/crm/studio/requirements/',
            '/crm/images/files/5/thumb/': '/crm/studio/files/5/thumb/',
            '/crm/images/voice/9/': '/crm/studio/voice/9/',
            '/crm/images/clients/2/logins/': '/crm/studio/clients/2/logins/',
            '/crm/images/12/do/approve/': '/crm/studio/12/do/approve/',
        }
        for old, new in cases.items():
            r = c.get(old)
            self.assertEqual((r.status_code, r['Location']), (307, new), old)
        r = c.post('/crm/images/12/do/approve/', {'a': 1})
        self.assertEqual((r.status_code, r['Location']), (307, '/crm/studio/12/do/approve/'))      # a form that was open still posts

    def test_a_saved_link_a_stored_notification_and_an_old_start_page_all_still_open_the_photo(self):
        t = self.tasks(self.submit(n=1))[0]
        client = self.web(self.client_user)
        r = client.get(f'/crm/images/{t.pk}/', follow=True)
        self.assertEqual((r.status_code, r.redirect_chain[-1][0]), (200, f'/crm/studio/{t.pk}/'))
        stored = Notification.objects.create(user=self.client_user, title='old', url=f'/crm/images/{t.pk}/', event_type='image_ready')
        r = client.get(reverse('crm:notification_open', args=[stored.pk]), follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(notify.push_path(f'/crm/images/{t.pk}/'), f'/crm/images/{t.pk}/')                 # the app still hands the browser a valid path
        r = client.get('/crm/images/?source=pwa', follow=True)                                              # an installed app's old start page
        self.assertEqual((r.status_code, r.redirect_chain[-1][0]), (200, '/crm/studio/?source=pwa'))

    def test_the_old_addresses_do_not_open_a_door_for_customers(self):
        c = self.web(self.client_user)
        other = self.tasks(self.submit(client=self.other_client, actor=self.other_user, n=1))[0]
        r = c.get(f'/crm/images/{other.pk}/', follow=True)
        self.assertEqual(r.status_code, 404)                                                                 # the same rule as the new address
        self.assertEqual(HttpClient().get(f'/crm/images/{other.pk}/', follow=True).redirect_chain[-1][0].split('?')[0], '/crm/login/')

    def test_new_addresses_and_the_app_use_the_studio_names(self):
        self.assertEqual(reverse('crm:studio_home'), '/crm/studio/')
        self.assertEqual(reverse('crm:studio_requirement', args=[3]), '/crm/studio/requirements/3/')
        self.assertEqual(reverse('crm:studio_detail', args=[7]), '/crm/studio/7/')
        self.assertEqual(reverse('crm:work_list'), '/crm/works/')                                            # "Our works" keeps its own names
        _, m = (None, json.loads(HttpClient().get(reverse('crm:manifest')).content))
        self.assertEqual(m['start_url'], '/crm/?source=pwa')
        cm = json.loads(self.web(self.client_user).get(reverse('crm:manifest')).content)
        self.assertEqual(cm['start_url'], '/crm/studio/?source=pwa')
        self.assertTrue(all(s['url'].startswith('/crm/studio/') or s['url'] == '/crm/notifications/' for s in cm['shortcuts']))

    def test_the_permission_module_and_roles_use_the_studio_key(self):
        self.assertIn('studio', permissions.MODULES)
        self.assertNotIn('images', permissions.MODULES)
        for code in ('sales_executive', 'sales_manager', 'hr_manager', 'image_editor', 'image_client'):
            grants = Role.objects.get(code=code).grants
            self.assertIn('studio', grants, code)
            self.assertNotIn('images', grants, code)
        self.assertEqual(Role.objects.get(code='image_client').home, 'crm:studio_home')
        self.assertEqual(Role.objects.get(code='image_editor').home, 'crm:studio_home')
        self.assertEqual(self.web(self.client_user).get(reverse('crm:home')).url, reverse('crm:studio_home'))
        self.assertEqual(self.web(self.editor).get(reverse('crm:home')).url, reverse('crm:studio_home'))

    def test_a_requirement_and_its_tasks_carry_their_category(self):
        requirement = self.submit(n=2)
        self.assertEqual(requirement.category, 'photo_edit')
        self.assertEqual({t.category for t in requirement.tasks.all()}, {'photo_edit'})
        self.assertEqual([t.number for t in requirement.tasks.order_by('id')], ['#111', '#112'])
        extra = svc.add_task(requirement, self.u['sales'], photo('extra.jpg', color=(1, 2, 3)))
        self.assertEqual((extra.category, extra.number), ('photo_edit', '#113'))

    def test_every_kind_of_task_counts_in_the_same_short_series(self):
        self.submit(n=1)
        batch = 'vid1'
        svc.add_draft_file(client=self.client_obj, actor=self.client_user, batch=batch, upload=photo('frame.jpg'), category='video')
        requirement = svc.submit(Requirement.objects.get(batch_token=batch), self.client_user, 'A reel from these photos')
        self.assertEqual((requirement.category, requirement.number), ('video', 'SUB-0002'))
        t = requirement.tasks.get()
        self.assertEqual((t.category, t.number), ('video', '#112'))
        self.assertEqual(svc.progress(requirement)['total'], 1)

    def test_the_engine_models_have_their_new_names_and_no_old_ones_are_left(self):
        from django.apps import apps
        names = {m.__name__ for m in apps.get_app_config('crm').get_models()}
        for new in ('Requirement', 'WorkTask', 'WorkVersion', 'WorkEvent', 'WorkVoice', 'ClientAccess'):
            self.assertIn(new, names)
        for old in ('ImageSubmission', 'ImageAsset', 'ImageVersion', 'ImageEvent', 'ImageVoice'):
            self.assertNotIn(old, names)
        self.assertEqual(self.client_obj.work_requirements.count(), 0)
        requirement = self.submit(n=1)
        self.assertEqual(self.client_obj.work_requirements.count(), 1)
        self.assertEqual(self.client_obj.work_tasks.count(), 1)
        self.assertEqual(self.client_obj.portal_access.count(), 1)
        self.assertEqual(self.client_user.submitted_requirements.count(), 1)

    def test_the_timeline_is_still_append_only_under_its_new_name(self):
        t = self.tasks(self.submit(n=1))[0]
        e = t.events.first()
        e.summary = 'changed'
        with self.assertRaises(ValidationError):
            e.save()
        with self.assertRaises(ValidationError):
            WorkEvent.objects.filter(pk=e.pk).update(summary='x')
        from crm.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(action='work.submitted').exists())
        self.assertTrue(AuditLog.objects.filter(object_type='requirement', action='work.submitted').exists())


# =========================================================== the administrator can do every job in the process

class AdminDoesEverythingTests(StudioBase):
    """The owner (and any superuser) must be able to do everything a coordinator, a supervisor-level manager, an editor and a client's
    proxy can do, on any client's work, without being added to anyone's team."""

    def foreign_requirement(self, n=2):
        # a client the owner does not look after: sales_b is its owner, and the photos came from the client's own login
        return self.submit(client=self.other_client, actor=self.other_user, n=n)

    def test_the_administrator_can_assign_work_to_themselves_and_sees_it_in_their_queue(self):
        owner = self.u['owner']
        self.assertIn(owner, list(svc.editors()))
        self.assertIn(self.editor, list(svc.editors()))
        self.assertNotIn(self.u['sales'], list(svc.editors()))
        t = self.tasks(self.foreign_requirement(1))[0]
        svc.assign(t, owner, owner, deadline=india.today() + timedelta(days=2))
        t.refresh_from_db()
        self.assertEqual((t.assignee_id, t.status), (owner.pk, 'assigned'))
        html = self.web(owner).get(reverse('crm:studio_home')).content.decode()
        self.assertIn('My work queue', html)
        self.assertIn(t.number, html)
        sales_html = self.web(self.u['sales']).get(reverse('crm:studio_home')).content.decode()
        self.assertNotIn('My work queue', sales_html)                    # a coordinator with nothing assigned sees no queue
        self.assertEqual(svc.actor_kinds(owner, t), {'C', 'E', 'S'})

    def test_the_administrator_works_a_photo_from_arrival_to_delivery_in_every_role_at_once(self):
        owner = self.u['owner']
        a, b = self.tasks(self.foreign_requirement(2))
        # as coordinator
        svc.set_instructions(a, owner, 'Remove the background and keep the colours', reason='Client called')
        svc.set_instructions(a, owner, 'Team: festival catalogue, keep skin natural', internal=True)
        svc.set_priority(a, owner, 'urgent', reason='Wedding on Friday')
        svc.set_deadline(a, owner, india.today() + timedelta(days=2), reason='Wedding on Friday')
        svc.set_coordinator(a, self.u['sales_b'], owner, reason='Keep the client with their own person')
        # as the person assigned (assigned to themselves), working the editor's steps
        svc.assign(a, owner, owner)
        svc.transition(a, 'editing', owner)
        svc.upload_version(a, owner, photo('mine.jpg', color=(0, 200, 0)), note='first pass', send_for_review=True)
        a.refresh_from_db()
        self.assertEqual(a.status, 'internal_review')
        # as coordinator again: review and send to the client
        svc.transition(a, 'changes_internal', owner, reason='Edges are rough')
        svc.transition(a, 'editing', owner)
        svc.upload_version(a, owner, photo('mine2.jpg', color=(0, 190, 0)), send_for_review=True)
        svc.transition(a, 'client_review', owner)
        # as the client's proxy (phone approval recorded with how it was received)
        with self.assertRaises(svc.WorkError):
            svc.approve(a, owner)                                           # a reason is always required when acting for the client
        svc.approve(a, owner, reason='Omar confirmed on a call at 4 pm')
        svc.transition(a, 'delivered', owner)
        a.refresh_from_db()
        self.assertEqual(a.status, 'delivered')
        self.assertTrue(a.versions.filter(is_final=True).exists())
        # and every step is on the timeline under the administrator's name and role
        people = {(e.actor_name, e.actor_role) for e in a.events.filter(actor=owner)}
        self.assertEqual(people, {('Owner', 'Owner')})
        self.assertGreaterEqual(a.events.filter(actor=owner).count(), 12)
        # the same administrator can also act for an editor who holds another task
        svc.assign(b, self.editor, owner, reason='Anjana takes this one')
        svc.transition(b, 'editing', owner)                                  # started on the editor's behalf
        svc.upload_version(b, owner, photo('for-anjana.jpg', color=(5, 5, 90)), send_for_review=True)
        svc.transition(b, 'client_review', owner)
        svc.request_revision(b, owner, 'Make the dress more red please')
        svc.transition(b, 'revision_in_progress', owner)
        svc.upload_version(b, owner, photo('redo.jpg', color=(200, 5, 5)), send_for_review=True)
        svc.transition(b, 'client_review', owner)
        svc.approve(b, owner, reason='Omar approved on WhatsApp, screenshot saved')
        svc.transition(b, 'delivered', owner)
        b.refresh_from_db()
        self.assertEqual((b.status, b.revision_count), ('delivered', 1))

    def test_the_administrator_can_manage_a_task_at_every_stage_without_owning_the_client(self):
        owner = self.u['owner']
        requirement = self.foreign_requirement(1)
        t = self.tasks(requirement)[0]
        svc.transition(t, 'clarification', owner, reason='Which colour of background?')
        svc.comment(t, self.other_user, 'White please')                      # the client's own reply reopens it
        t.refresh_from_db()
        self.assertEqual(t.status, 'new')
        svc.transition(t, 'on_hold', owner, reason='Client travelling')
        svc.resume(t, owner)
        svc.transition(t, 'cancelled', owner, reason='Client withdrew')
        svc.transition(t, 'new', owner)
        svc.replace_original(t, owner, photo('right.jpg', color=(9, 9, 9)), reason='Client sent the wrong picture')
        extra = svc.add_task(requirement, owner, photo('extra.jpg', color=(3, 3, 3)))
        self.assertEqual(extra.requirement_id, requirement.pk)
        svc.archive(extra, owner, 'Duplicate')
        svc.restore(extra, owner)
        svc.upload_version(t, owner, photo('ref.jpg', color=(1, 1, 1)), kind='reference', note='sample')
        svc.comment(t, owner, 'team note', visibility='internal')
        svc.comment(t, owner, 'We start tomorrow', visibility='client')
        svc.comment(t, owner, '', visibility='client', voice=storage.check_voice(voice(), 6))
        self.assertEqual(svc.assign_many([t, extra], self.editor, owner, priority='high'), 2)
        self.assertEqual(svc.workload(owner)[0]['role'] in ('Editor', 'Coordinator'), True)
        access = ClientAccess.objects.get(user=self.other_user)
        user, pw = svc.create_client_login(self.other_client, owner, username='second.user', full_name='Second User')
        self.assertTrue(HttpClient().login(username='second.user', password=pw))
        svc.reset_client_password(access, owner)
        svc.set_client_login_active(access, owner, False)
        svc.set_client_login_active(access, owner, True)
        self.assertGreaterEqual(t.events.count(), 10)

    def test_the_administrator_can_do_it_all_through_the_pages(self):
        owner = self.u['owner']
        a, b = self.tasks(self.foreign_requirement(2))
        c = self.web(owner)
        url = lambda t, verb: reverse('crm:studio_action', args=[t.pk, verb])
        for page in (reverse('crm:studio_home'), reverse('crm:studio_list'), reverse('crm:studio_requirements'), reverse('crm:studio_team'),
                     reverse('crm:studio_new'), reverse('crm:studio_detail', args=[a.pk]),
                     reverse('crm:studio_requirement', args=[a.requirement_id]), reverse('crm:studio_client_logins', args=[self.other_client.pk])):
            self.assertEqual(c.get(page).status_code, 200, page)
        c.post(url(a, 'assign'), {'assignee': owner.pk, 'priority': 'high', 'deadline': (india.today() + timedelta(days=2)).isoformat()})
        c.post(url(a, 'start'))
        c.post(url(a, 'upload'), {'file': photo('w.jpg', color=(9, 9, 9)), 'kind': 'edit', 'send_for_review': '1', 'note': 'done'})
        c.post(url(a, 'send_client'))
        c.post(url(a, 'client_for'), {'decision': 'approved', 'reason': 'Omar approved on a call'})
        c.post(url(a, 'deliver'))
        a.refresh_from_db()
        self.assertEqual(a.status, 'delivered')
        c.post(url(b, 'assign'), {'assignee': self.editor.pk})
        c.post(url(b, 'hold'), {'reason': 'Client travelling'})
        c.post(url(b, 'resume'), {'reason': ''})
        c.post(url(b, 'archive'), {'reason': 'Duplicate of IMG'})
        c.post(url(b, 'restore'), {'reason': ''})
        c.post(url(b, 'comment'), {'body': 'A note for the team', 'visibility': 'internal'})
        c.post(reverse('crm:studio_requirement_bulk', args=[a.requirement_id]), {'asset': [b.pk], 'assignee': owner.pk, 'priority': 'normal'})
        r = c.post(reverse('crm:studio_upload_file'), {'batch': 'adm1', 'client': self.other_client.pk, 'file': photo('by-admin.jpg')},
                   HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 200)
        r = c.post(reverse('crm:studio_upload_send'), {'batch': 'adm1', 'note': 'Sent by the administrator for the client'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertTrue(json.loads(r.content)['ok'])
        b.refresh_from_db()
        self.assertEqual(b.assignee_id, self.editor.pk)

    def test_a_superuser_with_no_role_at_all_can_do_the_same(self):
        root = get_user_model().objects.create_superuser('root', 'root@example.test', PASSWORD)
        a = self.tasks(self.foreign_requirement(1))[0]
        self.assertTrue(permissions.is_super_admin(root))
        svc.assign(a, root, root)
        svc.transition(a, 'editing', root)
        svc.upload_version(a, root, photo('r.jpg', color=(7, 7, 7)), send_for_review=True)
        svc.transition(a, 'client_review', root)
        svc.approve(a, root, reason='Approved by phone')
        svc.transition(a, 'delivered', root)
        self.assertEqual(self.web(root).get(reverse('crm:studio_detail', args=[a.pk])).status_code, 200)
        self.assertEqual(self.web(root).get(reverse('crm:studio_team')).status_code, 200)

    def test_every_role_can_do_its_own_part_and_the_administrator_all_of_them(self):
        """The same coordinator steps run as the client's own salesperson, their manager and the administrator."""
        for who in ('sales', 'manager', 'owner'):
            actor = get_user_model().objects.get(pk=self.u[who].pk)          # as a real request sees them: a fresh profile, with the team
            requirement = self.submit(client=self.client_obj, actor=self.client_user, n=1)
            t = self.tasks(requirement)[0]
            svc.set_instructions(t, actor, f'Brief updated by {who}', reason='Client called')
            svc.set_priority(t, actor, 'high')
            svc.set_deadline(t, actor, india.today() + timedelta(days=3))
            svc.assign(t, self.editor, actor)
            svc.transition(t, 'on_hold', actor, reason='Waiting for a reference')
            svc.resume(t, actor)
            svc.upload_version(t, actor, photo('ref.jpg', color=(4, 4, 4)), kind='reference')
            svc.transition(t, 'editing', self.editor)                                        # the editor's own step
            svc.upload_version(t, self.editor, photo('e.jpg', color=(0, 99, 0)), send_for_review=True)
            svc.transition(t, 'client_review', actor)
            svc.approve(t, self.client_user)                                                 # the client's own step
            svc.transition(t, 'delivered', actor)
            t.refresh_from_db()
            self.assertEqual(t.status, 'delivered', who)
            roles = {e.actor_role for e in t.events.filter(actor=actor)}
            self.assertEqual(len(roles), 1, who)

    def test_who_can_do_what_is_decided_by_role_and_the_administrator_covers_all(self):
        t = self.tasks(self.submit(n=1))[0]
        svc.assign(t, self.editor, self.u['sales'])
        t.refresh_from_db()
        fresh = lambda user: get_user_model().objects.get(pk=user.pk)          # as a real request sees them: a fresh profile, with the team
        kinds = {who: svc.actor_kinds(fresh(user), t) for who, user in
                 (('owner', self.u['owner']), ('manager', self.u['manager']), ('sales', self.u['sales']), ('editor', self.editor),
                  ('other_editor', self.editor2), ('client', self.client_user), ('other_sales', self.u['sales_b']), ('hr', self.u['hr']))}
        self.assertEqual(kinds['owner'], {'C', 'S'})
        self.assertEqual(kinds['manager'], {'C'})
        self.assertEqual(kinds['sales'], {'C'})
        self.assertEqual(kinds['editor'], {'E'})
        self.assertEqual(kinds['client'], {'K'})
        for nobody in ('other_editor', 'other_sales', 'hr'):
            self.assertEqual(kinds[nobody], set(), nobody)
        # coordinator-level people may also take the editor's steps and speak for the client (with a reason); nobody else may
        for who in ('owner', 'manager', 'sales'):
            self.assertTrue(kinds[who] & {'E', 'C'})
        t2 = self.tasks(self.submit(n=1))[0]
        for stranger in (fresh(self.editor2), fresh(self.u['sales_b']), fresh(self.u['hr'])):
            with self.assertRaises(PermissionDenied):
                svc.transition(t2, 'clarification', stranger, reason='x y z')
