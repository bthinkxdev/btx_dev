"""Drafts, watermarks, production files, references and questions on a task.

The person doing the work sends numbered drafts (each sealed once sent, at most six unless a supervisor allows more), the client sees
draft pictures with a watermark, the approved draft is turned into clean production files on delivery, and questions go to the team or
the client and come back with an answer and, if needed, reference files."""
from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.urls import reverse

from crm.models import Notification, WorkApproval, WorkTask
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
    def test_the_client_sees_drafts_watermarked_and_downloads_only_what_they_approved(self):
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
        resp = client.get(url + '?dl=1')                               # not approved yet: no download, sent to the picture's page
        self.assertRedirects(resp, reverse('crm:studio_image', args=[second.pk]), fetch_redirect_response=False)
        self.assertEqual(body(client.get(reverse('crm:studio_thumb', args=[second.pk]))), seen)
        self.assertEqual(body(staff.get(url)), original)               # the team sees the real file
        self.assertEqual(body(staff.get(url + '?proof=1')), seen)      # and can take the watermarked copy for WhatsApp
        svc.approve(a, self.client_user)
        self.assertEqual(body(client.get(url)), original)              # approved: the original, straight away
        self.assertEqual(body(client.get(url + '?dl=1')), original)
        first.refresh_from_db()
        self.assertEqual(first.decision, 'rejected')                   # the draft sent back keeps its reason
        self.assertIn('brighter', first.decision_reason)
        first_seen = body(client.get(reverse('crm:studio_file', args=[first.pk])))
        self.assertNotEqual(first_seen, open(svc.storage.get_storage()._path(first.storage_key), 'rb').read())   # the draft not chosen stays marked


class ImageTests(StudioBase):
    """Each picture has its own code (#111-V2), its own page, its own decision by the client and its own link to share."""

    def two_in_review(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        svc.transition(a, 'editing', self.editor)
        files = [svc.upload_version(a, self.editor, photo(f'poster-{i}.jpg', color=(i * 40, 90, 90)), position=i, total=2) for i in (1, 2)]
        svc.transition(a, 'internal_review', self.editor)
        svc.transition(a, 'client_review', self.u['sales'])
        a.refresh_from_db()
        return a, files

    def test_every_file_is_named_by_task_and_version(self):
        a, (one, two) = self.two_in_review()
        self.assertEqual((one.code, two.code), (f'{a.number}-V1', f'{a.number}-V2'))     # the client's own photo does not take a version
        resp = self.web(self.u['sales']).get(reverse('crm:studio_file', args=[one.pk]) + '?dl=1')
        self.assertIn(f'{a.number.lstrip("#")}-V1-poster-1.jpg', resp['Content-Disposition'])
        self.assertEqual(body(resp), open(svc.storage.get_storage()._path(one.storage_key), 'rb').read())   # the untouched original

    def test_only_the_work_is_numbered_as_versions(self):
        """References and the client's photos have their own numbers (R1, O1), so the first draft is always V1 and a production
        file carries on the same V series."""
        a = self.tasks(self.submit(n=1))[0]
        original = a.versions.get()
        self.assertEqual(original.code, f'{a.number}-O1')
        self.assign(a)
        svc.transition(a, 'editing', self.editor)
        ref1 = svc.upload_version(a, self.editor, photo('ref-1.jpg'), kind='reference')
        ref2 = svc.upload_version(a, self.editor, photo('ref-2.jpg'), kind='reference')
        draft = svc.upload_version(a, self.editor, photo('draft.jpg', color=(10, 90, 90)))
        self.assertEqual([ref1.code, ref2.code, draft.code], [f'{a.number}-R1', f'{a.number}-R2', f'{a.number}-V1'])
        page = self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[a.pk])).content.decode()
        self.assertIn('>V1</span>', page)
        self.assertIn('>R2</span>', page)

    def test_the_client_decides_picture_by_picture_and_the_draft_follows(self):
        a, (one, two) = self.two_in_review()
        client = self.web(self.client_user)
        page = client.get(reverse('crm:studio_image', args=[one.pk]))
        self.assertContains(page, f'Approve {one.code}')
        self.assertNotContains(page, '?dl=1')                          # no download before approving
        resp = client.post(reverse('crm:studio_image_decide', args=[one.pk]), {'decision': 'approved'})
        self.assertRedirects(resp, reverse('crm:studio_image', args=[two.pk]), fetch_redirect_response=False)   # on to the next one
        one.refresh_from_db()
        a.refresh_from_db()
        self.assertEqual((one.decision, a.status), ('approved', 'client_review'))   # one of two decided: still with the client
        self.assertEqual(body(client.get(reverse('crm:studio_file', args=[one.pk]) + '?dl=1')),
                         open(svc.storage.get_storage()._path(one.storage_key), 'rb').read())
        with self.assertRaises(svc.WorkError):                          # sending back needs a reason
            svc.decide_image(two, self.client_user, 'rejected', '')
        client.post(reverse('crm:studio_image_decide', args=[two.pk]), {'decision': 'rejected', 'reason': 'The price is too small',
                                                                         'suggestion': 'Put it in the top corner'})
        a.refresh_from_db()
        self.assertEqual(a.status, 'revision_requested')
        change = a.events.filter(kind='status', new_value='revision_requested').get()
        self.assertIn(f'{two.code}: The price is too small', change.reason)
        self.assertIn('Put it in the top corner', change.reason)
        self.assertTrue(WorkApproval.objects.filter(task=a, decision='revision').exists())
        self.assertTrue(Notification.objects.filter(user=self.editor, event_type='work_image_decision').exists())

    def test_approving_every_picture_approves_the_draft(self):
        a, files = self.two_in_review()
        for v in files:
            svc.decide_image(v, self.client_user, 'approved')
        a.refresh_from_db()
        self.assertEqual(a.status, 'approved')
        self.assertEqual(a.versions.filter(is_final=True).count(), 2)
        with self.assertRaises(svc.WorkError):                          # a decision is made once
            svc.decide_image(files[0], self.client_user, 'rejected', 'Changed my mind')

    def test_a_picture_sent_back_stays_sent_back_when_the_rest_is_approved(self):
        a, (one, two) = self.two_in_review()
        svc.decide_image(two, self.client_user, 'rejected', 'Wrong colour')
        svc.approve(a, self.client_user)                     # then the client approves the draft as a whole
        one.refresh_from_db()
        two.refresh_from_db()
        self.assertEqual((one.is_final, one.decision, two.is_final, two.decision), (True, 'approved', False, 'rejected'))
        self.assertFalse(svc.client_can_download(two))

    def test_only_the_client_decides_on_a_picture(self):
        a, (one, _) = self.two_in_review()
        self.assertFalse(svc.can_decide_image(self.u['sales'], one))
        with self.assertRaises(PermissionDenied):
            svc.decide_image(one, self.editor, 'approved')

    def test_a_shared_link_shows_the_picture_watermarked_to_anyone(self):
        a, (one, _) = self.two_in_review()
        link = svc.share_path(one)
        self.assertEqual(svc.share_path(one), link)                     # the same link every time
        anon = self.client_class()
        page = anon.get(link)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'property="og:image"')
        self.assertContains(page, one.code)
        self.assertNotContains(page, self.client_obj.display_name)      # the link does not say who the client is
        picture = anon.get(link + 'image.jpg')
        self.assertEqual(picture['Content-Type'], 'image/jpeg')
        self.assertNotEqual(body(picture), open(svc.storage.get_storage()._path(one.storage_key), 'rb').read())
        self.assertEqual(anon.get('/crm/v/not-a-real-link/').status_code, 404)
        self.assertEqual(anon.get(reverse('crm:studio_file', args=[one.pk])).status_code, 302)   # the file itself still needs signing in
        svc.transition(a, 'cancelled', self.u['owner'], reason='Client stopped the order')
        self.assertEqual(anon.get(link).status_code, 404)              # a cancelled task's links stop working

    def test_the_team_takes_a_whole_draft_as_a_zip(self):
        import io
        import zipfile
        a, (one, two) = self.two_in_review()
        resp = self.web(self.u['sales']).get(reverse('crm:studio_zip', args=[a.pk]) + '?group=draft-1')
        self.assertEqual(resp.status_code, 200)
        names = zipfile.ZipFile(io.BytesIO(body(resp))).namelist()
        self.assertEqual(sorted(names), sorted([one.download_name, two.download_name]))
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_zip', args=[a.pk]) + '?group=draft-1').status_code, 404)

    def test_the_task_page_shows_codes_and_what_waits_for_the_client(self):
        a, (one, _) = self.two_in_review()
        page = self.web(self.client_user).get(reverse('crm:studio_detail', args=[a.pk]))
        self.assertContains(page, '2 pictures are waiting for your decision')
        self.assertContains(page, one.code)
        staff = self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[a.pk]))
        self.assertContains(staff, 'All 2 as ZIP')
        self.assertEqual(self.web(self.u['sales']).get(reverse('crm:studio_image', args=[one.pk])).status_code, 200)


class ProductionTests(StudioBase):
    def test_production_files_come_after_approval_and_reach_the_client_on_delivery(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        with self.assertRaises(svc.WorkError):
            svc.upload_version(a, self.editor, photo('final.png', color=(5, 5, 5), fmt='PNG'), kind='final')
        svc.approve(a, self.client_user)
        v = svc.upload_version(a, self.editor, photo('final.png', color=(5, 5, 5), fmt='PNG'), kind='final')
        self.assertEqual((v.kind, v.label, v.client_visible), ('final', 'Production file', False))
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_production').exists())
        q = svc.ask_question(a, self.editor, 'Do you want the print size as well?', audience='client')   # questions still work while finishing
        svc.answer_question(q, self.client_user, 'Yes, A4 please')
        self.assertNotIn(v.pk, [x.pk for x in svc.versions_for(self.client_user, a)])
        svc.transition(a, 'delivered', self.u['sales'])
        self.assertIn(v.pk, [x.pk for x in svc.versions_for(self.client_user, a)])
        original = open(svc.storage.get_storage()._path(v.storage_key), 'rb').read()
        self.assertEqual(body(self.web(self.client_user).get(reverse('crm:studio_file', args=[v.pk]))), original)
        a.refresh_from_db()
        self.assertFalse(svc.can_ask(self.editor, a))                       # delivered: nothing more to ask


    def test_approved_work_stays_with_the_designer_until_the_production_files_are_in(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        a.category = 'creative'                       # a photo edit needs no production files; a design does
        a.save(update_fields=['category'])
        svc.approve(a, self.client_user)
        mine = lambda: svc.my_tasks(self.editor, 'to_me').filter(svc.open_q())          # noqa: E731
        ready = lambda: WorkTask.objects.filter(svc.ready_to_deliver_q())                 # noqa: E731
        self.assertIn(a.pk, mine().values_list('pk', flat=True))
        self.assertNotIn(a.pk, ready().values_list('pk', flat=True))
        page = self.web(self.editor).get(reverse('crm:studio_mine') + '?tab=to_me')
        self.assertContains(page, a.number)
        svc.upload_version(a, self.editor, photo('final.png', color=(7, 7, 7), fmt='PNG'), kind='final')
        self.assertNotIn(a.pk, mine().values_list('pk', flat=True))
        self.assertIn(a.pk, ready().values_list('pk', flat=True))
        self.assertContains(self.web(self.u['sales']).get(reverse('crm:studio_list') + '?quick=deliver'), a.number)
        svc.transition(a, 'delivered', self.u['sales'])
        self.assertNotIn(a.pk, ready().values_list('pk', flat=True))

    def test_an_approved_photo_edit_is_ready_to_deliver_at_once(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        svc.approve(a, self.client_user)
        self.assertNotIn(a.pk, svc.my_tasks(self.editor, 'to_me').filter(svc.open_q()).values_list('pk', flat=True))
        self.assertTrue(WorkTask.objects.filter(svc.ready_to_deliver_q(), pk=a.pk).exists())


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
