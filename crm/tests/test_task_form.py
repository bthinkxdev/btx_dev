"""One form creates every task: with a client or without, photos or not, from My tasks or from New task."""
from __future__ import annotations

import tempfile
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from crm.core import nav
from crm.models import Notification, Requirement, WorkTask
from crm.modules.studio import services as svc

from .test_studio import photo
from .test_task_centre import TaskCentreBase

XHR = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


@override_settings(CRM_PRIVATE_MEDIA_ROOT=tempfile.mkdtemp(prefix='task-form-'), CRM_IMAGE_BUCKET='')
class OneFormTests(TaskCentreBase):
    def create(self, user=None, headers=None, **data):
        data = {'title': 'New banner', 'assignee': str(self.dev.pk), 'client': 'none', 'category': 'other', **data}
        return self.web(user or self.sales).post(reverse('crm:studio_new'), data, **(headers or {}))

    def made(self):
        return WorkTask.objects.get()

    def test_the_form_offers_person_client_type_date_photos_and_voice_on_one_screen(self):
        r = self.web(self.sales).get(reverse('crm:studio_new'))
        for needle in ('Assign to', 'Our own team', 'Photo editing', 'Meeting', 'Due date', 'Photos or files', 'Voice note', 'More options'):
            self.assertContains(r, needle)

    def test_my_tasks_has_a_button_and_no_form_of_its_own(self):
        r = self.web(self.sales).get(reverse('crm:studio_mine'))
        self.assertTemplateNotUsed(r, 'crm/studio/_task_form.html')
        self.assertContains(r, f'href="{reverse("crm:studio_new")}" class="btn btn-primary"')

    def test_the_popup_is_on_every_page_for_someone_who_can_create(self):
        c = self.web(self.sales)
        for name in ('my_day', 'studio_mine', 'studio_list', 'lead_list', 'client_list', 'notification_list'):
            self.assertContains(c.get(reverse(f'crm:{name}')), 'id="task-popup"', count=1, msg_prefix=name)

    def test_there_is_no_popup_for_someone_who_cannot_create_or_for_a_client(self):
        self.assertNotContains(self.web(self.dev).get(reverse('crm:studio_mine')), 'id="task-popup"')
        self.assertNotContains(self.web(self.client_user).get(reverse('crm:studio_home')), 'id="task-popup"')

    def test_the_popup_is_given_the_form_alone(self):
        r = self.web(self.sales).get(reverse('crm:studio_new'), {'popup': '1', 'client': self.client_obj.pk})
        self.assertContains(r, 'data-task-form')
        self.assertNotContains(r, '<html')
        self.assertEqual(r.context['tf']['values']['client'], str(self.client_obj.pk))

    def test_someone_who_cannot_create_is_not_given_the_form(self):
        self.assertEqual(self.web(self.dev).get(reverse('crm:studio_new'), {'popup': '1'}).status_code, 403)

    def test_staying_on_the_page_gets_the_message_in_the_answer_and_not_again_later(self):
        c = self.web(self.sales)
        out = c.post(reverse('crm:studio_new'), {'title': 'Stay here', 'assignee': str(self.dev.pk), 'stay': '1'}, **XHR).json()
        self.assertIn('is with', out['message'])
        self.assertNotContains(c.get(reverse('crm:my_day')), out['message'])

    def test_a_title_and_a_person_are_enough(self):
        self.assertEqual(self.create().status_code, 302)
        task = self.made()
        self.assertEqual((task.title, task.assignee_id, task.client_id, task.status), ('New banner', self.dev.pk, None, 'assigned'))

    def test_photo_editing_for_a_client_is_an_ordinary_task(self):
        day = timezone.localdate() + timedelta(days=4)
        r = self.create(category='photo_edit', client=str(self.client_obj.pk), preferred_deadline=day.isoformat(),
                        reference_photos=[photo('one.jpg'), photo('two.jpg')])
        self.assertEqual(r.status_code, 302, r.content[:500])
        task = self.made()
        self.assertEqual((task.category, task.client_id, task.assignee_id, task.deadline), ('photo_edit', self.client_obj.pk, self.dev.pk, day))
        self.assertEqual(task.versions.filter(kind='reference').count(), 2)

    def test_the_first_photo_is_the_picture_on_the_card(self):
        self.create(category='photo_edit', reference_photos=[photo('one.jpg'), photo('two.jpg')])
        task = svc.with_thumbs(WorkTask.objects.all(), self.sales).get()
        self.assertEqual(task.thumb_id, task.versions.order_by('number').first().pk)

    def test_a_meeting_comes_from_the_same_form(self):
        when = (timezone.localtime() + timedelta(days=2)).strftime('%Y-%m-%dT11:30')
        r = self.create(category='meeting', title='Show the catalogue', meeting_at=when, meeting_place='Office')
        self.assertEqual(r.status_code, 302)
        self.assertTrue(self.made().is_meeting)

    def test_deciding_the_person_later_leaves_it_unassigned(self):
        self.assertEqual(self.create(assignee='later').status_code, 302)
        self.assertIsNone(self.made().assignee_id)

    def test_leaving_the_person_blank_is_pointed_out_and_nothing_is_created(self):
        r = self.create(assignee='')
        self.assertContains(r, 'Choose who this task is for.')
        self.assertContains(r, 'New banner')
        self.assertFalse(Requirement.objects.exists())

    def test_someone_elses_client_cannot_be_named(self):
        r = self.create(user=self.u['sales_b'], client=str(self.client_obj.pk))
        self.assertContains(r, 'Choose the client from the list')
        self.assertFalse(Requirement.objects.exists())

    def test_from_my_tasks_you_stay_on_my_tasks(self):
        r = self.create(**{'from': 'mine'})
        self.assertEqual(r['Location'], reverse('crm:studio_mine') + '?tab=by_me')

    def test_the_page_script_gets_the_address_to_send_files_to(self):
        out = self.create(headers=XHR).json()
        task = self.made()
        self.assertEqual((out['ok'], out['number'], out['files_url']), (True, task.number, reverse('crm:studio_task_file', args=[task.pk])))

    def test_a_mistake_is_answered_without_leaving_the_page(self):
        r = self.create(headers=XHR, title='')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.json()['ok'])
        self.assertFalse(Requirement.objects.exists())

    def test_files_follow_one_at_a_time_without_a_notification_each(self):
        out = self.create(headers=XHR).json()
        before = Notification.objects.count()
        c = self.web(self.sales)
        for f in (photo('one.jpg'), photo('two.jpg'), SimpleUploadedFile('brief.pdf', b'%PDF-1.4 the brief')):
            r = c.post(out['files_url'], {'file': f}, **XHR)
            self.assertEqual((r.status_code, r.json()), (200, {'ok': True}))
        self.assertEqual(self.made().versions.filter(kind='reference', client_visible=True).count(), 3)
        self.assertEqual(Notification.objects.count(), before)

    def test_a_file_that_is_not_what_it_says_is_refused(self):
        out = self.create(headers=XHR).json()
        r = self.web(self.sales).post(out['files_url'], {'file': SimpleUploadedFile('clip.mp4', b'not a video at all')}, **XHR)
        self.assertEqual(r.status_code, 400)
        self.assertFalse(self.made().versions.exists())

    def test_only_the_person_who_made_it_or_looks_after_it_attaches_files_this_way(self):
        out = self.create(headers=XHR).json()
        r = self.web(self.dev).post(out['files_url'], {'file': photo()}, **XHR)
        self.assertEqual(r.status_code, 403)
        self.assertFalse(self.made().versions.exists())

    def test_a_client_login_cannot_use_the_file_address(self):
        out = self.create(headers=XHR, client=str(self.client_obj.pk)).json()
        r = self.web(self.client_user).post(out['files_url'], {'file': photo()}, **XHR)
        self.assertEqual(r.status_code, 404)

    def test_the_old_addresses_lead_to_the_one_form(self):
        c = self.web(self.sales)
        new = reverse('crm:studio_new')
        self.assertRedirects(c.get(reverse('crm:studio_upload') + f'?client={self.client_obj.pk}'),
                             f'{new}?type=photo_edit&client={self.client_obj.pk}', fetch_redirect_response=False)
        self.assertRedirects(c.get(reverse('crm:studio_new_form', args=['video'])), f'{new}?type=video', fetch_redirect_response=False)

    def test_a_client_still_has_their_own_upload_page(self):
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_upload')).status_code, 200)

    def test_the_menu_has_one_way_in(self):
        items = next(row[3] for _, rows in nav.MENU for row in rows if row[0] == 'studio') if hasattr(nav, 'MENU') else None
        r = self.web(self.sales).get(reverse('crm:studio_mine'))
        self.assertNotContains(r, reverse('crm:studio_upload'))
        self.assertContains(r, reverse('crm:studio_new'))
        if items:
            self.assertNotIn('crm:studio_upload', [i[1] for i in items])
