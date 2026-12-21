"""Drafts, watermarks, production files, references and questions on a task.

The person doing the work sends numbered drafts (each sealed once sent, at most six unless a supervisor allows more), the client sees
draft pictures with a watermark, the approved draft is turned into clean production files on delivery, and questions go to the team or
the client and come back with an answer and, if needed, reference files."""
from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.urls import reverse

from crm.models import Notification, WorkApproval
from crm.modules.studio import services as svc

from .test_studio import StudioBase, photo


def body(resp) -> bytes:
    return b''.join(resp.streaming_content) if getattr(resp, 'streaming', False) else resp.content


class DraftTests(StudioBase):
    def started(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        svc.transition(a, 'editing', self.editor)
        a.refresh_from_db()
        return a

    def test_files_belong_to_a_numbered_draft_that_is_sealed_once_sent(self):
        a = self.started()
        v1 = svc.upload_version(a, self.editor, photo('a.jpg', color=(1, 1, 1)))
        v2 = svc.upload_version(a, self.editor, photo('b.jpg', color=(2, 2, 2)))
        self.assertEqual((v1.draft, v2.draft, v1.label), (1, 1, 'Draft 1'))
        svc.transition(a, 'internal_review', self.editor)
        a.refresh_from_db()
        self.assertEqual(a.drafts_sent, 1)
        svc.transition(a, 'changes_internal', self.u['sales'], reason='Logo is too small')
        with self.assertRaises(svc.WorkError) as caught:           # the same file cannot come back as the next draft
            svc.upload_version(a, self.editor, photo('a-again.jpg', color=(1, 1, 1)))
        self.assertIn('Draft 1', str(caught.exception))
        v3 = svc.upload_version(a, self.editor, photo('c.jpg', color=(3, 3, 3)), send_for_review=True)
        a.refresh_from_db()
        self.assertEqual((v3.draft, v3.label, a.drafts_sent, a.status), (2, 'Draft 2', 2, 'internal_review'))
        self.assertEqual(list(a.draft_files(1).values_list('pk', flat=True)), [v1.pk, v2.pk])   # Draft 1 was never changed

    def test_the_whole_draft_goes_to_the_client_and_the_whole_draft_is_approved(self):
        a = self.started()
        files = [svc.upload_version(a, self.editor, photo(f'{i}.jpg', color=(i, 50, 50)), position=i, total=2) for i in (1, 2)]
        self.assertEqual([v.label for v in files], ['Draft 1 · 1 of 2', 'Draft 1 · 2 of 2'])
        svc.transition(a, 'internal_review', self.editor)
        svc.transition(a, 'client_review', self.u['sales'])
        self.assertEqual(sorted(v.pk for v in svc.versions_for(self.client_user, a) if v.kind == 'edit'), sorted(v.pk for v in files))
        svc.approve(a, self.client_user)
        a.refresh_from_db()
        self.assertEqual(a.versions.filter(is_final=True).count(), 2)
        self.assertEqual(WorkApproval.objects.get(task=a).draft, 1)
        self.assertIn('Draft 1', a.events.filter(kind='status', new_value='approved').get().summary)

    def test_after_the_last_draft_only_a_supervisor_can_allow_another(self):
        a = self.started()
        a.draft_limit = 1
        a.save(update_fields=['draft_limit'])
        svc.upload_version(a, self.editor, photo('a.jpg', color=(9, 1, 1)), send_for_review=True)
        svc.transition(a, 'changes_internal', self.u['sales'], reason='Brighter please')
        with self.assertRaises(svc.WorkError):
            svc.upload_version(a, self.editor, photo('b.jpg', color=(9, 2, 1)))
        with self.assertRaises(PermissionDenied):
            svc.allow_more_drafts(a, self.editor, 'I need one more')
        svc.allow_more_drafts(a, self.u['owner'], 'Client changed the offer')
        v = svc.upload_version(a, self.editor, photo('b.jpg', color=(9, 2, 1)))
        self.assertEqual(v.draft, 2)


class WatermarkTests(StudioBase):
    def test_the_client_sees_drafts_watermarked_and_gets_the_approved_one_clean_on_delivery(self):
        a = self.to_review(self.tasks(self.submit(n=1))[0])          # Draft 1
        first = a.latest_edit()
        svc.transition(a, 'client_review', self.u['sales'])
        svc.request_revision(a, self.client_user, 'Make it brighter please')
        svc.transition(a, 'revision_in_progress', self.editor)
        second = svc.upload_version(a, self.editor, photo('edit2.jpg', color=(250, 250, 0)), send_for_review=True)
        svc.transition(a, 'client_review', self.u['sales'])
        client, staff = self.web(self.client_user), self.web(self.u['sales'])
        url = reverse('crm:studio_file', args=[second.pk])
        original = open(svc.storage.get_storage()._path(second.storage_key), 'rb').read()
        seen = body(client.get(url))
        self.assertNotEqual(seen, original)
        self.assertEqual(seen[:2], b'\xff\xd8')                       # a JPEG copy, not the file itself
        self.assertEqual(body(client.get(url + '?dl=1')), seen)        # downloading gives the same watermarked copy
        self.assertEqual(body(client.get(reverse('crm:studio_thumb', args=[second.pk]))), seen)
        self.assertEqual(body(staff.get(url)), original)               # the team sees the real file
        self.assertEqual(body(staff.get(url + '?proof=1')), seen)      # and can take the watermarked copy for WhatsApp
        svc.approve(a, self.client_user)
        svc.transition(a, 'delivered', self.u['sales'])
        self.assertEqual(body(client.get(url)), original)              # delivered: the approved draft comes clean
        first_seen = body(client.get(reverse('crm:studio_file', args=[first.pk])))
        self.assertNotEqual(first_seen, open(svc.storage.get_storage()._path(first.storage_key), 'rb').read())   # the draft not chosen stays marked


class ProductionTests(StudioBase):
    def test_production_files_come_after_approval_and_reach_the_client_on_delivery(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        with self.assertRaises(svc.WorkError):
            svc.upload_version(a, self.editor, photo('final.png', color=(5, 5, 5), fmt='PNG'), kind='final')
        svc.approve(a, self.client_user)
        v = svc.upload_version(a, self.editor, photo('final.png', color=(5, 5, 5), fmt='PNG'), kind='final')
        self.assertEqual((v.kind, v.label, v.client_visible), ('final', 'Production file', False))
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_production').exists())
        self.assertNotIn(v.pk, [x.pk for x in svc.versions_for(self.client_user, a)])
        svc.transition(a, 'delivered', self.u['sales'])
        self.assertIn(v.pk, [x.pk for x in svc.versions_for(self.client_user, a)])
        original = open(svc.storage.get_storage()._path(v.storage_key), 'rb').read()
        self.assertEqual(body(self.web(self.client_user).get(reverse('crm:studio_file', args=[v.pk]))), original)


class ReferenceTests(StudioBase):
    def test_the_person_doing_the_work_can_add_references_and_choose_who_sees_them(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        quiet = svc.upload_version(a, self.editor, photo('idea.jpg', color=(7, 7, 7)), kind='reference')
        shown = svc.upload_version(a, self.editor, photo('style.jpg', color=(8, 8, 8)), kind='reference', share=True)
        self.assertEqual((quiet.client_visible, shown.client_visible), (False, True))
        self.assertEqual([v.pk for v in svc.versions_for(self.client_user, a) if v.kind == 'reference'], [shown.pk])


class QuestionTests(StudioBase):
    def test_a_question_to_the_client_is_answered_with_a_reference_and_work_never_stops(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        svc.transition(a, 'editing', self.editor)
        q = svc.ask_question(a, self.editor, 'Can you send the logo in high quality?', audience='client')
        a.refresh_from_db()
        self.assertEqual(a.status, 'editing')
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_question').exists())
        self.assertEqual(list(svc.questions_for(self.client_user, a)), [q])
        html = self.web(self.client_user).get(reverse('crm:studio_detail', args=[a.pk])).content.decode()
        self.assertIn('a question', html)
        svc.answer_question(q, self.client_user, 'Here it is', files=[photo('logo.png', color=(0, 0, 9), fmt='PNG')])
        q.refresh_from_db()
        self.assertFalse(q.is_open)
        ref = a.versions.filter(kind='reference').latest('id')
        self.assertTrue(ref.client_visible)
        self.assertTrue(Notification.objects.filter(user=self.editor, event_type='work_answer').exists())
        with self.assertRaises(svc.WorkError):
            svc.answer_question(q, self.client_user, 'Again')

    def test_a_question_to_the_team_stays_inside_the_team(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        q = svc.ask_question(a, self.editor, 'Which offer price goes on it?')
        self.assertEqual(list(svc.questions_for(self.client_user, a)), [])
        self.assertEqual(a.events.filter(kind='question').get().visibility, 'internal')
        self.assertFalse(svc.can_answer(self.editor, q))                # the person who asked closes it instead
        self.assertFalse(svc.can_answer(self.client_user, q))
        svc.answer_question(q, self.u['sales'], '499 rupees')
        q.refresh_from_db()
        self.assertEqual((q.answer, q.answered_by_id), ('499 rupees', self.u['sales'].pk))

    def test_the_asker_can_close_a_question_that_is_no_longer_needed(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        q = svc.ask_question(a, self.editor, 'Is the deadline still Friday?')
        svc.close_question(q, self.editor)
        q.refresh_from_db()
        self.assertTrue(q.closed_without_answer)
        self.assertFalse(q.is_open)


class DraftPageTests(StudioBase):
    def test_the_next_step_reads_upload_then_submit_the_draft(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        svc.transition(a, 'editing', self.editor)
        page = lambda: self.web(self.editor).get(reverse('crm:studio_detail', args=[a.pk])).content.decode()  # noqa: E731
        self.assertIn('Upload Draft 1', page())
        self.assertIn('Ask a question', page())
        svc.upload_version(a, self.editor, photo('a.jpg', color=(4, 4, 4)))
        self.assertIn('Submit Draft 1 for review', page())
        r = self.web(self.editor).post(reverse('crm:studio_action', args=[a.pk, 'send_review']))
        self.assertEqual(r.status_code, 302)
        a.refresh_from_db()
        self.assertEqual((a.status, a.drafts_sent), ('internal_review', 1))
