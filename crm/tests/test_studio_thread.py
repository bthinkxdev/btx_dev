"""The task conversation: updates with pictures and voice, shown step by step, each one shared on WhatsApp with its own link.

Messages carry pictures (kept as references of the task, tied to the message). The thread shows each draft sent with its pictures and
each decision with the picture decided on. What the client can see gets a private link that opens without signing in, pictures
watermarked; a team-only update links to the task, behind sign-in. Approved work is not reworked on the client's word."""
from __future__ import annotations

from urllib.parse import unquote

from django.core.exceptions import PermissionDenied
from django.test import Client as HttpClient
from django.urls import reverse

from crm.models import WorkVersion
from crm.modules.studio import services as svc

from .test_studio import StudioBase, photo

BASE = 'https://crm.example'


def body(resp) -> bytes:
    return b''.join(resp.streaming_content) if getattr(resp, 'streaming', False) else resp.content


class MessagePictureTests(StudioBase):
    def setUp(self):
        super().setUp()
        self.a = self.tasks(self.submit(n=1))[0]
        self.assign(self.a)

    def test_a_message_carries_pictures_seen_by_whoever_can_read_it(self):
        team = svc.comment(self.a, self.u['sales'], 'Client wants a bigger logo', files=[photo('ref.jpg', color=(1, 2, 3))])
        shown = svc.comment(self.a, self.u['sales'], 'Like this one', visibility='client', files=[photo('ref2.jpg', color=(4, 5, 6))])
        hidden, seen = team.attachments.get(), shown.attachments.get()
        self.assertEqual((hidden.kind, hidden.client_visible, seen.client_visible), ('reference', False, True))
        self.assertIn('(with 1 picture)', team.summary)
        client_thread = {e.pk: e for e in svc.thread_for(self.client_user, self.a)}
        self.assertNotIn(team.pk, client_thread)
        self.assertEqual([v.pk for v in client_thread[shown.pk].files], [seen.pk])
        visible = {v.pk for v in svc.versions_for(self.client_user, self.a)}
        self.assertIn(seen.pk, visible)
        self.assertNotIn(hidden.pk, visible)

    def test_pictures_alone_are_a_message_and_the_limit_holds(self):
        e = svc.comment(self.a, self.client_user, files=[photo('x.jpg', color=(9, 9, 9)), photo('y.jpg', color=(8, 8, 8))])
        self.assertEqual((e.kind, e.attachments.count(), e.visibility), ('comment', 2, 'client'))
        self.assertIn('sent 2 pictures', e.summary)
        with self.assertRaises(svc.WorkError):
            svc.comment(self.a, self.client_user, 'too many', files=[photo(f'{i}.jpg', color=(i, i, i)) for i in range(svc.MAX_POST_FILES + 1)])
        with self.assertRaises(svc.WorkError):
            svc.comment(self.a, self.client_user, '')

    def test_a_finished_task_takes_no_pictures_from_the_client(self):
        self.a.status = 'delivered'
        self.a.save(update_fields=['status'])
        self.assertFalse(svc.can_attach(self.client_user, self.a))
        with self.assertRaises(PermissionDenied):
            svc.comment(self.a, self.client_user, 'One more thing', files=[photo('late.jpg')])
        svc.comment(self.a, self.client_user, 'Thank you!')                            # words are still welcome

    def test_the_comment_form_sends_pictures(self):
        resp = self.web(self.client_user).post(reverse('crm:studio_action', args=[self.a.pk, 'comment']),
                                               {'body': 'Please use this photo', 'files': [photo('p.jpg', color=(7, 7, 7))]})
        self.assertEqual(resp.status_code, 302)
        e = self.a.events.filter(kind='comment').last()
        self.assertEqual(e.attachments.count(), 1)


class ThreadTests(StudioBase):
    def test_each_draft_sent_and_each_decision_shows_its_pictures(self):
        a = self.tasks(self.submit(n=1))[0]
        self.assign(a)
        svc.transition(a, 'editing', self.editor)
        d1 = [svc.upload_version(a, self.editor, photo(f'{i}.jpg', color=(i, 90, 90)), position=i, total=2) for i in (1, 2)]
        svc.transition(a, 'internal_review', self.editor)
        svc.transition(a, 'client_review', self.u['sales'])
        svc.decide_image(d1[0], self.client_user, 'rejected', reason='Make it brighter')
        team = {e.pk: e for e in svc.thread_for(self.u['sales'], a)}
        sent = a.events.get(kind='status', new_value='internal_review')
        self.assertEqual(team[sent.pk].look, 'card')
        self.assertEqual([v.pk for v in team[sent.pk].files], [v.pk for v in d1])
        client = {e.pk: e for e in svc.thread_for(self.client_user, a)}
        shown = a.events.get(kind='status', new_value='client_review')
        self.assertEqual([v.pk for v in client[shown.pk].files], [v.pk for v in d1])
        decision = a.events.get(kind='image_decision')
        self.assertEqual([v.pk for v in client[decision.pk].files], [d1[0].pk])
        lines = [e for e in client.values() if e.look == 'line']
        self.assertTrue(all(e.share is None for e in lines))


class ShareTests(StudioBase):
    def setUp(self):
        super().setUp()
        self.a = self.to_client(self.tasks(self.submit(n=1))[0])
        self.draft = self.a.latest_edit()

    def shared(self, e, user):
        return next(x for x in svc.thread_for(user, self.a, base=BASE) if x.pk == e.pk).share

    def test_a_client_visible_update_gets_a_public_link_and_a_team_note_does_not(self):
        public = svc.comment(self.a, self.u['sales'], 'Here is the new draft, please review', visibility='client')
        team = svc.comment(self.a, self.u['sales'], 'Internal: client is slow to reply')
        s = self.shared(public, self.u['sales'])
        self.assertTrue(s['public'])
        self.assertTrue(s['link'].startswith(BASE + '/crm/v/t/'))
        text = unquote(s['wa'])
        self.assertIn(f'*{self.a.number}: {self.a.title}*', text)
        self.assertIn('please review', text)
        t = self.shared(team, self.u['sales'])
        self.assertFalse(t['public'])
        self.assertEqual(t['link'], f'{BASE}{svc.url_for(self.a)}#ev-{team.pk}')
        self.assertIn('Open (sign in)', unquote(t['wa']))

    def test_the_public_page_shows_the_update_its_pictures_and_every_step(self):
        e = svc.comment(self.a, self.client_user, 'Change the colour to blue', files=[photo('idea.jpg', color=(0, 0, 200))])
        team_note = svc.comment(self.a, self.u['sales'], 'Secret team note')
        token = svc.post_token(e)
        page = HttpClient().get(reverse('crm:studio_public_post', args=[token]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        self.assertIn('Change the colour to blue', html)
        self.assertIn('Step by step', html)
        self.assertNotIn('Secret team note', html)
        self.assertIn('og:image', html)
        ref = e.attachments.get()
        pic = HttpClient().get(reverse('crm:studio_public_post_file', args=[token, ref.pk]))
        self.assertEqual(pic.status_code, 200)
        # a draft picture is always the watermarked copy
        draft = HttpClient().get(reverse('crm:studio_public_post_file', args=[token, self.draft.pk]))
        self.assertEqual(draft.status_code, 200)
        self.assertEqual(draft['Content-Type'], 'image/jpeg')
        self.assertTrue(WorkVersion.objects.get(pk=self.draft.pk).proof_key)
        # nothing team-only opens through a link
        self.assertEqual(HttpClient().get(reverse('crm:studio_public_post', args=[svc.post_token(team_note)])).status_code, 404)

    def test_a_wrong_link_or_a_hidden_picture_does_not_open(self):
        e = svc.comment(self.a, self.client_user, 'Looks good so far')
        token = svc.post_token(e)
        self.assertEqual(HttpClient().get(reverse('crm:studio_public_post', args=[token + 'x'])).status_code, 404)
        self.assertEqual(HttpClient().get(reverse('crm:studio_public_post', args=[f'{e.pk + 1}:forged'])).status_code, 404)
        hidden = svc.comment(self.a, self.u['sales'], 'team ref', files=[photo('team.jpg', color=(3, 3, 3))]).attachments.get()
        self.assertEqual(HttpClient().get(reverse('crm:studio_public_post_file', args=[token, hidden.pk])).status_code, 404)
        svc.transition(self.a, 'on_hold', self.u['sales'], reason='Client away')
        svc.archive(self.a, self.u['sales'], 'Client left')
        self.assertEqual(HttpClient().get(reverse('crm:studio_public_post', args=[token])).status_code, 404)

    def test_the_task_page_offers_a_share_on_each_update(self):
        svc.comment(self.a, self.client_user, 'Please make the text bigger')
        resp = self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[self.a.pk]))
        html = resp.content.decode()
        self.assertIn('https://wa.me/?text=', html)
        self.assertIn('/crm/v/t/', html)
        self.assertIn('Add pictures', html)


class ApprovedIsFinalTests(StudioBase):
    def test_after_approval_the_client_cannot_ask_for_another_round(self):
        a = self.to_client(self.tasks(self.submit(n=1))[0])
        svc.approve(a, self.client_user)
        a.refresh_from_db()
        self.assertNotIn('revision_requested', {k for k, who in svc.moves_from(a).items() if 'K' in who})
        with self.assertRaises(PermissionDenied):
            svc.request_revision(a, self.client_user, 'Actually change it again')
        svc.transition(a, 'revision_requested', self.u['sales'], reason='Spelling mistake we made in the phone number')
        a.refresh_from_db()
        self.assertEqual(a.status, 'revision_requested')
