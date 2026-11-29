"""Phase 5 of the studio: the quality check before the client sees work, publishing records, and proof of how the client approved."""
from __future__ import annotations

from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from crm.models import Notification, QaCheck, QaItem, WorkApproval, WorkPublication
from crm.modules.studio import release
from crm.modules.studio import services as svc
from crm.modules.studio import storage

from .test_studio import photo
from .test_studio_delivery import DeliveryBase, pass_qa


class ReleaseBase(DeliveryBase):
    def in_review(self, category='creative'):
        """A task whose finished work is waiting in internal review. Returns (task, specialist)."""
        task, who = self.working(category)
        svc.upload_version(task, who, photo('draft.jpg', color=(9, 99, 9)), send_for_review=True)
        task.refresh_from_db()
        return task, who

    def with_client(self):
        task, who = self.in_review()
        pass_qa(task, self.u['sales'])
        svc.transition(task, 'client_review', self.u['sales'])
        task.refresh_from_db()
        return task, who

    def approved(self):
        task, who = self.with_client()
        svc.approve(task, self.client_user)
        task.refresh_from_db()
        return task, who


# =========================================================== quality check

class QualityCheckTests(ReleaseBase):
    def test_every_kind_of_work_but_photos_starts_with_a_checklist(self):
        for category in ('creative', 'video', 'advertisement', 'website', 'campaign', 'other'):
            self.assertTrue(release.items_for(category).exists(), category)
        self.assertFalse(release.items_for('photo_edit').exists())

    def test_photo_work_is_never_held_up_by_a_check(self):
        task = self.to_client(self.tasks(self.submit(n=1))[0])
        self.assertEqual(task.status, 'client_review')

    def test_work_cannot_go_to_the_client_until_every_check_passes(self):
        task, _ = self.in_review()
        with self.assertRaisesMessage(svc.WorkError, '0 of 5'):
            svc.transition(task, 'client_review', self.u['sales'])
        items = list(release.items_for('creative'))
        state = release.record_qa(task, self.u['sales'], {i.pk: (True, '') for i in items[:3]})
        self.assertEqual((state['passed'], state['total'], state['complete']), (3, 5, False))
        with self.assertRaisesMessage(svc.WorkError, '3 of 5'):
            svc.transition(task, 'client_review', self.u['sales'])
        release.record_qa(task, self.u['sales'], {i.pk: (True, '') for i in items})
        svc.transition(task, 'client_review', self.u['sales'])
        task.refresh_from_db()
        self.assertEqual(task.status, 'client_review')

    def test_a_failed_check_is_kept_with_its_note_and_blocks_sending(self):
        task, _ = self.in_review()
        items = list(release.items_for('creative'))
        release.record_qa(task, self.u['sales'], {i.pk: (i is not items[0], 'Logo is the old one' if i is items[0] else '') for i in items})
        state = release.qa_state(task)
        self.assertFalse(state['complete'])
        bad = QaCheck.objects.get(task=task, passed=False)
        self.assertEqual((bad.label, bad.note, bad.checked_by_id), (items[0].label, 'Logo is the old one', self.u['sales'].pk))
        self.assertTrue(task.events.filter(kind='qa').exists())

    def test_checks_are_added_not_overwritten_and_the_newest_result_counts(self):
        task, _ = self.in_review()
        items = list(release.items_for('creative'))
        release.record_qa(task, self.u['sales'], {})
        release.record_qa(task, self.u['sales'], {i.pk: (True, '') for i in items})
        self.assertEqual(QaCheck.objects.filter(task=task).count(), 10)
        self.assertTrue(release.qa_state(task)['complete'])

    def test_a_new_version_has_to_be_checked_again(self):
        task, who = self.in_review()
        pass_qa(task, self.u['sales'])
        self.assertTrue(release.qa_state(task)['complete'])
        svc.transition(task, 'changes_internal', self.u['sales'], reason='Move the logo')
        svc.transition(task, 'editing', who)
        svc.upload_version(task, who, photo('v2.jpg', color=(1, 80, 1)), send_for_review=True)
        task.refresh_from_db()
        self.assertFalse(release.qa_state(task)['complete'])
        with self.assertRaises(svc.WorkError):
            svc.transition(task, 'client_review', self.u['sales'])

    def test_the_person_who_made_it_and_the_client_cannot_check_it(self):
        task, who = self.in_review()
        for user in (who, self.client_user, self.fresh(self.ads)):
            with self.assertRaises(PermissionDenied):
                release.record_qa(task, user, {})
        self.assertEqual(QaCheck.objects.count(), 0)

    def test_checking_happens_in_internal_review_only(self):
        task, who = self.working('creative')
        with self.assertRaises(svc.WorkError):
            release.record_qa(task, self.u['sales'], {})
        svc.upload_version(task, who, photo('x.jpg', color=(3, 3, 3)))
        with self.assertRaises(svc.WorkError):
            release.record_qa(task, self.u['sales'], {})

    def test_a_supervisor_stepping_in_is_not_held_by_the_check(self):
        task, _ = self.in_review()
        svc.intervene(task, 'client_review', self.u['owner'], reason='The client is waiting, sending now')
        task.refresh_from_db()
        self.assertEqual(task.status, 'client_review')

    def test_a_kind_of_work_with_no_checks_goes_straight_through(self):
        QaItem.objects.filter(category='creative').update(is_active=False)
        task, _ = self.in_review()
        svc.transition(task, 'client_review', self.u['sales'])
        task.refresh_from_db()
        self.assertEqual(task.status, 'client_review')

    def test_the_task_page_shows_the_check_to_the_team_and_never_to_the_client(self):
        task, _ = self.in_review()
        self.login('sales')
        page = self.client.get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertContains(page, 'Quality check')
        self.assertContains(page, 'Spelling and wording are correct')
        items = list(release.items_for('creative'))
        data = {f'qa_{i.pk}': '1' for i in items}
        r = self.client.post(reverse('crm:studio_action', args=[task.pk, 'qa']), data)
        self.assertEqual(r.status_code, 302)
        self.assertTrue(release.qa_state(task)['complete'])
        task.refresh_from_db()
        svc.transition(task, 'client_review', self.u['sales'])
        page = self.web(self.client_user).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertNotContains(page, 'Quality check')
        self.assertNotContains(page, 'Spelling and wording')


class QaSettingsTests(ReleaseBase):
    def test_an_administrator_words_adds_and_switches_off_checks(self):
        self.login('owner')
        page = self.client.get(reverse('crm:studio_qa_settings') + '?category=video')
        self.assertContains(page, 'Audio is clear')
        self.client.post(reverse('crm:studio_qa_settings'), {'category': 'video', 'label': 'Subtitles are in Malayalam', 'sort': '5'})
        self.assertTrue(QaItem.objects.filter(category='video', label='Subtitles are in Malayalam', is_active=True).exists())
        item = QaItem.objects.get(label='Subtitles are in Malayalam')
        self.client.post(reverse('crm:studio_qa_settings'), {'category': 'video', 'item': item.pk, 'label': 'Subtitles are right', 'sort': '5'})
        item.refresh_from_db()
        self.assertEqual(item.label, 'Subtitles are right')
        self.client.post(reverse('crm:studio_qa_settings'), {'do': 'toggle', 'category': 'video', 'item': item.pk})
        item.refresh_from_db()
        self.assertFalse(item.is_active)

    def test_switching_checks_off_changes_what_blocks_work_but_not_what_was_recorded(self):
        task, _ = self.in_review()
        pass_qa(task, self.u['sales'])
        QaItem.objects.filter(category='creative').update(is_active=False)
        self.assertTrue(release.qa_state(task)['complete'])
        self.assertEqual(QaCheck.objects.filter(task=task).count(), 5)

    def test_only_those_who_configure_may_change_them(self):
        for who in ('sales', 'hr'):
            self.login(who)
            self.assertEqual(self.client.get(reverse('crm:studio_qa_settings')).status_code, 403, who)
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_qa_settings')).status_code, 403)


# =========================================================== publishing

class PublishingTests(ReleaseBase):
    def test_publishing_is_planned_after_approval_and_moves_the_task_to_scheduled(self):
        task, _ = self.with_client()
        with self.assertRaises(svc.WorkError):
            release.schedule(task, self.u['sales'], channel='instagram')
        svc.approve(task, self.client_user)
        when = timezone.now() + timedelta(days=2)
        pub = release.schedule(task, self.u['sales'], channel='instagram', planned_at=when, note='Evening post')
        task.refresh_from_db()
        self.assertEqual((task.status, pub.status, pub.channel), ('scheduled', 'planned', 'instagram'))
        release.schedule(task, self.u['sales'], channel='facebook')
        task.refresh_from_db()
        self.assertEqual((task.status, task.publications.count()), ('scheduled', 2))
        self.assertTrue(task.events.filter(kind='publication', visibility='client').exists())

    def test_an_unknown_channel_is_refused(self):
        task, _ = self.approved()
        with self.assertRaises(svc.WorkError):
            release.schedule(task, self.u['sales'], channel='carrier-pigeon')

    def test_the_specialist_marks_it_published_with_the_link_and_the_client_is_told(self):
        task, who = self.approved()
        pub = release.schedule(task, self.u['sales'], channel='instagram')
        release.mark_published(pub, who, url='https://instagram.com/p/abc123')
        pub.refresh_from_db()
        self.assertEqual((pub.status, pub.url, pub.published_by_id), ('published', 'https://instagram.com/p/abc123', who.pk))
        self.assertIsNotNone(pub.published_at)
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_published_client').exists())
        with self.assertRaises(svc.WorkError):
            release.mark_published(pub, who)                                      # already published

    def test_a_bad_link_is_refused(self):
        task, who = self.approved()
        pub = release.schedule(task, self.u['sales'], channel='website')
        with self.assertRaises(svc.WorkError):
            release.mark_published(pub, who, url='javascript:alert(1)')
        pub.refresh_from_db()
        self.assertEqual(pub.status, 'planned')

    def test_the_specialist_cannot_plan_and_the_client_cannot_publish(self):
        task, who = self.approved()
        with self.assertRaises(PermissionDenied):
            release.schedule(task, who, channel='instagram')
        pub = release.schedule(task, self.u['sales'], channel='instagram')
        with self.assertRaises(PermissionDenied):
            release.mark_published(pub, self.client_user)

    def test_work_cannot_be_delivered_while_publishing_is_still_planned(self):
        task, who = self.approved()
        a = release.schedule(task, self.u['sales'], channel='instagram')
        b = release.schedule(task, self.u['sales'], channel='facebook')
        with self.assertRaisesMessage(svc.WorkError, '2 planned publications'):
            svc.transition(task, 'delivered', self.u['sales'])
        release.mark_published(a, who, url='https://example.test/a')
        with self.assertRaisesMessage(svc.WorkError, '1 planned publication is'):
            svc.transition(task, 'delivered', self.u['sales'])
        with self.assertRaises(svc.WorkError):
            release.cancel_publication(b, self.u['sales'], '')                    # a reason is needed
        release.cancel_publication(b, self.u['sales'], 'Client dropped Facebook')
        svc.transition(task, 'delivered', self.u['sales'])
        task.refresh_from_db()
        self.assertEqual(task.status, 'delivered')

    def test_work_with_no_publishing_is_delivered_as_before(self):
        task, _ = self.approved()
        svc.transition(task, 'delivered', self.u['sales'])
        task.refresh_from_db()
        self.assertEqual(task.status, 'delivered')

    def test_the_client_sees_where_it_went_but_not_internal_notes_or_cancelled_plans(self):
        task, who = self.approved()
        live = release.schedule(task, self.u['sales'], channel='instagram', note='Internal: agency account')
        gone = release.schedule(task, self.u['sales'], channel='facebook')
        release.mark_published(live, who, url='https://instagram.com/p/xyz')
        release.cancel_publication(gone, self.u['sales'], 'Not needed any more')
        page = self.web(self.client_user).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertContains(page, 'Where it goes')
        self.assertContains(page, 'https://instagram.com/p/xyz')
        self.assertNotContains(page, 'Internal: agency account')
        self.assertEqual([x.channel for x in page.context['publications']], ['instagram'])          # the cancelled plan is not listed
        self.assertNotContains(page, 'Not needed any more')
        team = self.web(self.fresh(self.u['sales'])).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertContains(team, 'Facebook')

    def test_publishing_is_planned_and_finished_from_the_task_page(self):
        task, _ = self.approved()
        self.login('sales')
        self.assertContains(self.client.get(reverse('crm:studio_detail', args=[task.pk])), 'Plan publishing')
        r = self.client.post(reverse('crm:studio_action', args=[task.pk, 'publish_plan']), {'channel': 'youtube', 'planned_at': '2030-01-05T18:30', 'note': 'Premiere'})
        self.assertEqual(r.status_code, 302)
        pub = WorkPublication.objects.get(task=task)
        self.assertEqual((pub.channel, timezone.localtime(pub.planned_at).hour), ('youtube', 18))
        self.client.post(reverse('crm:studio_action', args=[task.pk, 'publish_done']), {'publication': pub.pk, 'url': 'https://youtu.be/abc'})
        pub.refresh_from_db()
        self.assertEqual(pub.status, 'published')
        r = self.client.post(reverse('crm:studio_action', args=[task.pk, 'publish_plan']), {'channel': 'x', 'planned_at': 'not a date'}, follow=True)
        self.assertContains(r, 'valid date')


# =========================================================== approval evidence

class ApprovalEvidenceTests(ReleaseBase):
    def test_the_clients_own_approval_is_recorded_as_given_in_the_portal(self):
        task, _ = self.with_client()
        svc.approve(task, self.client_user)
        ap = WorkApproval.objects.get(task=task)
        self.assertEqual((ap.decision, ap.channel, ap.on_behalf, ap.given_by_name, ap.recorded_by_id), ('approved', 'portal', False, 'Asha Menon', self.client_user.pk))
        self.assertEqual(ap.version.kind, 'edit')                                 # what exactly was approved

    def test_a_revision_request_is_recorded_too(self):
        task, _ = self.with_client()
        svc.request_revision(task, self.client_user, 'Make the offer bigger')
        ap = WorkApproval.objects.get(task=task)
        self.assertEqual((ap.decision, ap.note), ('revision', 'Make the offer bigger'))

    def test_a_decision_recorded_by_the_team_keeps_the_route_the_person_and_the_proof(self):
        task, _ = self.with_client()
        shot = SimpleUploadedFile('whatsapp.png', b'\x89PNG\r\n\x1a\n' + b'0' * 300, content_type='image/png')
        svc.transition(task, 'approved', self.u['sales'], reason='Asha said yes on WhatsApp',
                       evidence={'channel': 'whatsapp', 'given_by': 'Asha Menon (owner)', 'file': shot})
        ap = WorkApproval.objects.get(task=task)
        self.assertEqual((ap.channel, ap.on_behalf, ap.given_by_name, ap.recorded_by_id), ('whatsapp', True, 'Asha Menon (owner)', self.u['sales'].pk))
        self.assertTrue(ap.evidence_key)
        self.assertEqual((ap.evidence_name, ap.evidence_mime), ('whatsapp.png', 'image/png'))
        self.assertTrue(storage.get_storage().exists(ap.evidence_key))

    def test_without_proof_a_recorded_decision_still_notes_how_it_arrived(self):
        task, _ = self.with_client()
        svc.transition(task, 'approved', self.u['sales'], reason='Approved on a call')
        ap = WorkApproval.objects.get(task=task)
        self.assertEqual((ap.on_behalf, ap.channel, ap.evidence_key), (True, 'other', ''))

    def test_proof_that_is_not_a_picture_or_document_is_refused_and_nothing_changes(self):
        task, _ = self.with_client()
        for bad in (SimpleUploadedFile('run.exe', b'MZ\x90\x00' + b'0' * 50), SimpleUploadedFile('fake.png', b'this is text'),
                    SimpleUploadedFile('clip.mp4', b'\x00\x00\x00\x18ftypmp42' + b'0' * 50)):
            with self.assertRaises(storage.WorkFileError, msg=bad.name):
                svc.transition(task, 'approved', self.u['sales'], reason='Approved on a call', evidence={'channel': 'call', 'file': bad})
        task.refresh_from_db()
        self.assertEqual(task.status, 'client_review')
        self.assertEqual(WorkApproval.objects.count(), 0)

    def test_the_team_downloads_the_proof_and_the_client_cannot(self):
        task, _ = self.with_client()
        shot = SimpleUploadedFile('mail.pdf', b'%PDF-1.4\n' + b'0' * 100, content_type='application/pdf')
        svc.transition(task, 'approved', self.u['sales'], reason='Approved by email', evidence={'channel': 'email', 'given_by': 'Asha', 'file': shot})
        ap = WorkApproval.objects.get()
        self.login('sales')
        r = self.client.get(reverse('crm:studio_evidence', args=[ap.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertIn('attachment', r['Content-Disposition'])
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_evidence', args=[ap.pk])).status_code, 404)
        self.assertEqual(self.web(self.other_user).get(reverse('crm:studio_evidence', args=[ap.pk])).status_code, 404)

    def test_the_decision_form_carries_the_route_the_person_and_the_proof(self):
        task, _ = self.with_client()
        self.login('sales')
        shot = SimpleUploadedFile('shot.jpg', b'\xff\xd8\xff\xe0' + b'0' * 200, content_type='image/jpeg')
        r = self.client.post(reverse('crm:studio_action', args=[task.pk, 'client_for']),
                             {'decision': 'approved', 'reason': 'Said yes on WhatsApp', 'channel': 'whatsapp', 'given_by': 'Asha', 'evidence': shot})
        self.assertEqual(r.status_code, 302)
        ap = WorkApproval.objects.get()
        self.assertEqual((ap.channel, ap.given_by_name, bool(ap.evidence_key)), ('whatsapp', 'Asha', True))

    def test_the_record_shows_to_the_team_and_not_to_the_client(self):
        task, _ = self.with_client()
        svc.transition(task, 'approved', self.u['sales'], reason='Approved on a call', evidence={'channel': 'call', 'given_by': 'Asha Menon'})
        self.login('sales')
        page = self.client.get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertContains(page, 'How the client decided')
        self.assertContains(page, 'Phone call')
        self.assertNotContains(self.web(self.client_user).get(reverse('crm:studio_detail', args=[task.pk])), 'How the client decided')
