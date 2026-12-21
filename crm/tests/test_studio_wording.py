"""Videos, designs and ads are never called photos: in messages, timelines, buttons, errors or pages. Photo work keeps its own words."""
from __future__ import annotations

import re
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from crm.core import india
from crm.models import Notification, WorkEvent, WorkTask
from crm.modules.studio import jobs, release
from crm.modules.studio import services as svc

from .test_studio import photo
from .test_studio_delivery import DeliveryBase, mp4, pass_qa

WRONG = re.compile(r'\b(photos?|editor|editing)\b', re.I)


class WordingBase(DeliveryBase):
    def assertNoPhotoWords(self, text, where):
        found = WRONG.search(text or '')
        if found:
            around = ' '.join(text[max(0, found.start() - 200):found.end() + 200].split())
            self.fail(f'{where}: ...{around}...')

    def life(self, category):
        """Request to delivery, with a question, a hold and a round of changes on the way."""
        task, who = self.working(category)
        sales = self.u['sales']
        svc.transition(task, 'clarification', who, reason='Which logo should we use?')
        svc.transition(task, 'ready', sales)
        svc.assign(task, who, sales)
        svc.transition(task, 'editing', who)
        svc.transition(task, 'on_hold', sales, reason='Waiting for the offer')
        svc.resume(task, sales, 'Offer received')
        svc.upload_version(task, who, mp4(), send_for_review=True)
        pass_qa(task, sales)
        svc.transition(task, 'client_review', sales)
        svc.request_revision(task, self.client_user, 'Make the offer bigger')
        svc.transition(task, 'revision_in_progress', who)
        svc.upload_version(task, who, mp4('v2.mp4'), send_for_review=True)
        pass_qa(task, sales)
        svc.transition(task, 'client_review', sales)
        svc.approve(task, self.client_user)
        svc.transition(task, 'delivered', sales)
        task.refresh_from_db()
        return task, who


class NonPhotoWordingTests(WordingBase):
    def test_nothing_anyone_is_told_calls_it_a_photo(self):
        for category in ('video', 'creative', 'advertisement'):
            self.life(category)
        for n in Notification.objects.filter(event_type__startswith='work_'):
            self.assertNoPhotoWords(f'{n.title} {n.body}', f'notification {n.event_type}')
        for e in WorkEvent.objects.all():
            self.assertNoPhotoWords(f'{e.summary} {e.client_summary}', f'timeline {e.kind}')

    def test_the_client_reads_the_right_word(self):
        self.life('video')
        titles = set(Notification.objects.filter(user=self.client_user).values_list('title', flat=True))
        self.assertIn('Your video is ready', titles)
        self.assertIn('Your video has been delivered', titles)
        summaries = set(WorkEvent.objects.values_list('client_summary', flat=True))
        for line in ('Work has started.', 'Your video is ready for you to review (Draft 1).', 'Your video was delivered.', 'The video is on hold.',
                     'The video is moving again.'):
            self.assertIn(line, summaries)

    def test_each_kind_has_its_own_word(self):
        words = {c: svc.noun(c) for c in ('photo_edit', 'creative', 'video', 'advertisement', 'website', 'campaign', 'other')}
        self.assertEqual(words, {'photo_edit': 'photo', 'creative': 'design', 'video': 'video', 'advertisement': 'ad', 'website': 'website update',
                                 'campaign': 'campaign', 'other': 'request'})

    def test_a_video_being_made_reads_as_in_progress_to_the_client(self):
        task, _ = self.working('video')
        self.assertEqual(task.client_label, 'In progress')

    def test_errors_use_the_right_word(self):
        task, who = self.working('video')
        sales = self.u['sales']
        for run in (lambda: svc.transition(task, 'internal_review', who), lambda: svc.resume(task, sales), lambda: svc.archive(task, sales, ''),
                    lambda: svc.assign(task, who, sales), lambda: svc.replace_original(task, sales, photo(), reason='Wrong one')):
            with self.assertRaises(svc.WorkError) as caught:
                run()
            if 'Only a photo can be replaced' not in str(caught.exception):            # the one message that is about photos on purpose
                self.assertNoPhotoWords(str(caught.exception), 'error')

    def test_reminders_use_the_right_word(self):
        task, _ = self.life('video')
        late, _ = self.working('advertisement')
        WorkTask.objects.filter(pk=late.pk).update(deadline=india.today() - timedelta(days=1))
        waiting = self.request('creative').tasks.get()
        WorkTask.objects.filter(pk=waiting.pk).update(status='client_review', client_wait_since=timezone.now() - timedelta(days=5))
        unclaimed = self.request('video', brief={'video_type': 'Reel or short video', 'video_objective': 'x'}).tasks.get()
        WorkTask.objects.filter(pk=unclaimed.pk).update(created_at=timezone.now() - timedelta(hours=10))
        Notification.objects.all().delete()
        jobs.reminders()
        self.assertTrue(Notification.objects.exists())
        for n in Notification.objects.all():
            self.assertNoPhotoWords(f'{n.title} {n.body}', n.event_type)

    def test_the_task_page_and_its_buttons_use_the_right_word(self):
        task, _ = self.working('video')
        for user in (self.u['sales'], self.client_user):
            page = self.web(user).get(reverse('crm:studio_detail', args=[task.pk])).content.decode()
            body = page[page.index('<main'):page.index('</main>')]
            body = re.sub(r'<(script|style)[\s\S]*?</\1>', ' ', body)
            text = re.sub(r'<[^>]+>', ' ', body).replace('A photo, a video, a PDF or an Office document', ' ')   # the upload box lists every type
            self.assertNoPhotoWords(text, f'task page for {user}')

    def test_a_video_request_page_does_not_offer_to_add_photos_and_refuses_them(self):
        req = self.request('video', brief={'video_type': 'Reel or short video', 'video_objective': 'Showroom'})
        page = self.web(self.u['sales']).get(reverse('crm:studio_requirement', args=[req.pk]))
        self.assertNotContains(page, 'Add photos')
        self.assertContains(page, '1 video')
        with self.assertRaises(svc.WorkError):
            svc.add_task(req, self.u['sales'], photo())
        self.assertEqual(req.tasks.count(), 1)

    def test_only_a_photo_can_be_replaced(self):
        task, _ = self.working('video')
        with self.assertRaisesMessage(svc.WorkError, 'Only a photo can be replaced'):
            svc.replace_original(task, self.u['sales'], photo(), reason='Wrong picture')

    def test_a_specialists_workload_number_opens_their_work(self):
        task, who = self.working('video')
        page = self.web(self.u['owner']).get(reverse('crm:studio_team'))
        self.assertContains(page, f'?assignee={who.pk}')
        self.assertNotContains(page, f'?coordinator={who.pk}')


class PhotoWordingStaysTests(WordingBase):
    def test_photo_work_still_speaks_of_photos(self):
        task = self.to_client(self.tasks(self.submit(n=1))[0])
        titles = set(Notification.objects.filter(user=self.client_user).values_list('title', flat=True))
        self.assertIn('Your edited photo is ready', titles)
        self.assertIn(f'Editing started on {task.number}', titles)
        self.assertEqual(WorkTask.objects.get(pk=task.pk).noun, 'photo')
        page = self.web(self.u['sales']).get(reverse('crm:studio_requirement', args=[task.requirement_id]))
        self.assertContains(page, 'Add photos')
        self.assertContains(page, '1 photo')
