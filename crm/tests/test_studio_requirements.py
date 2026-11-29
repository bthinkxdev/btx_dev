"""Phase 2 of the studio: requirements with structured briefs, requests entered for clients, the four kinds of note, the supervisor,
the specialists, and an administrator who can do all of it."""
from __future__ import annotations

import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client as HttpClient
from django.urls import reverse

from crm.core import india, permissions
from crm.models import BriefField, Notification, Requirement, Role, UserProfile, WorkEvent, WorkNote, WorkTask
from crm.modules.studio import briefs
from crm.modules.studio import services as svc
from crm.modules.studio import storage

from .test_studio import PASSWORD, StudioBase, photo, voice


class RequirementCase(StudioBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        User = get_user_model()
        for code, username, first in (('studio_supervisor', 'super1', 'Sheela'), ('creative_specialist', 'designer1', 'Dev'), ('ads_expert', 'ads1', 'Ravi')):
            u = User.objects.create_user(username, f'{username}@example.test', PASSWORD, first_name=first)
            UserProfile.objects.get_or_create(user=u)[0].roles.set([Role.objects.get(code=code)])
            setattr(cls, username, u)
        cls.supervisor, cls.designer, cls.ads = cls.super1, cls.designer1, cls.ads1

    def setUp(self):
        super().setUp()
        for u in (self.supervisor, self.designer, self.ads):
            permissions.clear_cache(u)

    def fresh(self, user):
        return get_user_model().objects.get(pk=user.pk)

    def request(self, category='creative', actor=None, client=None, **kw):
        data = dict(client=client or self.client_obj, actor=actor or self.client_user, category=category, title='Diwali offer poster',
                    description='A poster for the Diwali sale with the new offer', platforms=['Instagram'], brief={'creative_type': 'Poster'})
        data.update(kw)
        return svc.create_requirement(**data)


# =========================================================== the questions are configurable and asked per category

class BriefTests(RequirementCase):
    def test_every_category_has_its_own_questions_and_photo_editing_has_none(self):
        for category in ('creative', 'video', 'advertisement', 'website', 'campaign'):
            self.assertTrue(briefs.fields_for(category).exists(), category)
        self.assertEqual(list(briefs.fields_for('photo_edit')), [])
        keys = {c: {f.key for f in briefs.fields_for(c)} for c in ('creative', 'video', 'advertisement')}
        self.assertIn('creative_type', keys['creative'])
        self.assertIn('video_objective', keys['video'])
        self.assertIn('ad_objective', keys['advertisement'])
        self.assertFalse(keys['creative'] & keys['video'])                         # a client is never asked an irrelevant question

    def test_required_answers_are_enforced_and_the_answers_are_kept_with_their_questions(self):
        clean, errors = briefs.validate('video', {'b_video_type': 'Reel or short video'})
        self.assertIn('video_objective', errors)
        clean, errors = briefs.validate('video', {'b_video_type': 'Reel or short video', 'b_video_objective': 'Show the new showroom',
                                                  'b_duration': '15 to 30 seconds'})
        self.assertEqual(errors, {})
        self.assertEqual([(r['label'], r['value']) for r in clean][:2], [('What kind of video?', 'Reel or short video'), ('What should the video achieve?', 'Show the new showroom')])
        _, bad = briefs.validate('video', {'b_video_type': 'Space opera', 'b_video_objective': 'x'})
        self.assertIn('video_type', bad)                                           # an answer must be one of the choices
        _, bad = briefs.validate('advertisement', {'b_landing_url': 'not a web address'})
        self.assertIn('landing_url', bad)

    def test_several_choices_are_kept_as_a_list(self):
        clean, errors = briefs.validate('advertisement', {'b_ad_objective': 'Sales', 'b_ad_platforms': ['Google Search', 'YouTube'], 'b_promoted': 'Sarees',
                                                          'b_target_audience': 'Women 25 to 45 in Kochi'})
        self.assertEqual(errors, {})
        self.assertEqual(next(r['value'] for r in clean if r['key'] == 'ad_platforms'), 'Google Search, YouTube')

    def test_an_administrator_can_reword_add_and_switch_off_questions(self):
        self.login('owner')
        page = self.client.get(reverse('crm:studio_brief_settings') + '?category=video')
        self.assertEqual(page.status_code, 200)
        self.assertIn('What should the video achieve?', page.content.decode())
        r = self.client.post(reverse('crm:studio_brief_settings'), {'do': 'save', 'category': 'video', 'key': 'music', 'label': 'Music you like', 'kind': 'text',
                                                                      'required': '', 'choices': '', 'help_text': '', 'sort': '90'})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(BriefField.objects.filter(category='video', key='music', is_active=True).exists())
        self.client.post(reverse('crm:studio_brief_settings'), {'do': 'toggle', 'category': 'video', 'key': 'script'})
        self.assertNotIn('script', {f.key for f in briefs.fields_for('video')})
        # an old request keeps the question as it was asked
        req = self.request('video', brief={'video_type': 'Reel or short video', 'video_objective': 'Showroom', 'script': 'Open on the door'})
        BriefField.objects.filter(category='video', key='video_objective').update(label='Reworded later')
        self.assertIn('What should the video achieve?', [r['label'] for r in req.brief])

    def test_only_those_who_configure_may_change_the_questions(self):
        for who in ('sales', 'hr', 'dev'):
            self.login(who)
            self.assertEqual(self.client.get(reverse('crm:studio_brief_settings')).status_code, 403, who)


# =========================================================== a client raises a request

class ClientRequestTests(RequirementCase):
    def test_a_client_raises_a_creative_request_and_it_enters_the_workflow(self):
        req = self.request()
        self.assertEqual((req.category, req.source, req.on_behalf), ('creative', 'portal', False))
        self.assertTrue(req.number.startswith('SUB-'))
        task = req.tasks.get()
        self.assertEqual((task.category, task.status, task.title, task.number), ('creative', 'new', 'Diwali offer poster', 'TSK-0001'))
        self.assertEqual(task.coordinator_id, self.u['sales'].pk)                       # the client's owner coordinates
        self.assertEqual((req.title, req.platforms, req.priority), ('Diwali offer poster', 'Instagram', 'normal'))
        self.assertEqual(req.brief[0]['value'], 'Poster')
        self.assertEqual(req.submitted_by_id, self.client_user.pk)
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_requirement').exists())
        self.assertTrue(Notification.objects.filter(user=self.supervisor, event_type='work_requirement_admin').exists())
        self.assertTrue(task.events.filter(kind='uploaded').exists() or req.events.filter(kind='submitted').exists())

    def test_the_description_must_have_12_characters_or_a_voice_message(self):
        with self.assertRaises(svc.WorkError):
            self.request(description='short')
        req = self.request(description='', voice=storage.check_voice(voice(), 9))
        self.assertEqual(req.voices.get().seconds, 9)

    def test_a_title_is_required_and_the_brief_is_validated(self):
        with self.assertRaises(svc.WorkError):
            self.request(title='  ')
        with self.assertRaises(svc.WorkError) as cm:
            self.request('video', brief={'video_type': 'Reel or short video'})
        self.assertIn('What should the video achieve?', str(cm.exception))

    def test_reference_photos_links_deadline_and_priority_are_kept(self):
        deadline = india.today() + timedelta(days=6)
        req = self.request(photos=[photo('ref1.jpg', color=(1, 2, 3)), photo('ref2.jpg', color=(4, 5, 6))], links=['https://example.test/a', 'https://example.test/b'],
                           preferred_deadline=deadline, priority='urgent')
        task = req.tasks.get()
        self.assertEqual(task.versions.filter(kind='reference').count(), 2)
        self.assertTrue(all(v.client_visible for v in task.versions.filter(kind='reference')))
        self.assertEqual(req.reference_links, ['https://example.test/a', 'https://example.test/b'])
        self.assertEqual((req.preferred_deadline, task.client_deadline, task.priority), (deadline, deadline, 'urgent'))
        with self.assertRaises(svc.WorkError):
            self.request(links=['javascript:alert(1)'])                                      # only web addresses

    def test_the_whole_request_page_flow_for_a_client(self):
        c = self.web(self.client_user)
        chooser = c.get(reverse('crm:studio_new')).content.decode()
        for label in ('Photo editing', 'Creative design', 'Video', 'Advertising', 'Website', 'Campaign'):
            self.assertIn(label, chooser, label)
        form = c.get(reverse('crm:studio_new_form', args=['advertisement'])).content.decode()
        for needle in ('What is the goal of the advertisement?', 'Who should see it?', 'Preferred deadline', 'Record a voice message'):
            self.assertIn(needle, form, needle)
        self.assertNotIn('What kind of video?', form)                                        # only the advertising questions
        self.assertNotIn('Assigned coordinator', form)                                       # staff-only fields are not shown to a client
        r = c.post(reverse('crm:studio_new_form', args=['advertisement']), {
            'title': 'Onam sale ads', 'description': 'Run Meta ads for our Onam sale next week', 'platforms': ['Facebook', 'Instagram'], 'priority': 'normal',
            'preferred_deadline': (india.today() + timedelta(days=4)).isoformat(), 'links': 'https://example.test/offer',
            'b_ad_objective': 'Sales', 'b_ad_platforms': ['Facebook and Instagram'], 'b_promoted': 'Onam sarees', 'b_target_audience': 'Women in Kerala',
            'reference_photos': [photo('one.jpg')]})
        self.assertEqual(r.status_code, 302, r.content[:400])
        req = Requirement.objects.get(title='Onam sale ads')
        self.assertEqual((req.category, req.platforms), ('advertisement', 'Facebook, Instagram'))
        self.assertEqual(r.url, reverse('crm:studio_detail', args=[req.tasks.get().pk]))
        detail = c.get(r.url).content.decode()
        self.assertIn('Onam sarees', detail)                                                  # the client sees their own brief

    def test_a_form_with_mistakes_comes_back_with_the_answers_kept(self):
        c = self.web(self.client_user)
        r = c.post(reverse('crm:studio_new_form', args=['video']), {'title': 'Showroom reel', 'description': 'tiny', 'b_video_type': 'Reel or short video'})
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('Showroom reel', html)
        self.assertIn('at least 12 characters', html)
        self.assertIn('What should the video achieve?', html)
        self.assertFalse(Requirement.objects.filter(title='Showroom reel').exists())

    def test_photo_editing_still_goes_through_the_upload_page(self):
        r = self.web(self.client_user).get(reverse('crm:studio_new_form', args=['photo_edit']))
        self.assertEqual((r.status_code, r.url), (302, reverse('crm:studio_upload')))

    def test_a_client_cannot_raise_a_request_for_someone_elses_company(self):
        req = self.request(client=self.other_client, actor=self.client_user)
        self.assertEqual(req.client_id, self.client_obj.pk)                                  # the person's own company is always used


# =========================================================== coordinators and supervisors raise requests for clients

class OnBehalfTests(RequirementCase):
    def test_a_coordinator_records_a_whatsapp_request_and_it_is_marked_as_entered_for_the_client(self):
        sales = self.fresh(self.u['sales'])
        req = self.request(actor=sales, source='whatsapp', requested_by='Asha Menon (owner)', coordinator_note='Asha is in a hurry, she wants it today')
        self.assertEqual((req.source, req.on_behalf, req.requested_by_name, req.submitted_by_id), ('whatsapp', True, 'Asha Menon (owner)', sales.pk))
        task = req.tasks.get()
        note = task.notes.get()
        self.assertEqual((note.kind, note.author_id, note.shared), ('coordinator', sales.pk, False))
        self.assertIn('hurry', note.body)
        self.assertIn('WhatsApp', ' '.join(e.summary for e in req.events.all()))
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_received').exists())      # the client is told it arrived

    def test_source_and_requester_are_validated_and_only_staff_may_set_them(self):
        sales = self.fresh(self.u['sales'])
        with self.assertRaises(svc.WorkError):
            self.request(actor=sales, source='carrier pigeon')
        req = self.request(actor=self.client_user, source='whatsapp', requested_by='Someone')
        self.assertEqual((req.source, req.requested_by_name, req.on_behalf), ('portal', '', False))     # a client cannot claim another channel

    def test_a_supervisor_creates_a_request_with_an_instruction_for_the_team(self):
        sup = self.fresh(self.supervisor)
        req = self.request(actor=sup, client=self.client_obj, source='call', supervisor_note='Make this the first job today. Keep the old logo.',
                           coordinator=self.fresh(self.u['sales']))
        task = req.tasks.get()
        n = task.notes.get(kind='supervisor')
        self.assertEqual((n.author_id, task.supervisor_id), (sup.pk, sup.pk))
        self.assertEqual(task.coordinator_id, self.u['sales'].pk)

    def test_a_coordinator_cannot_leave_a_supervisor_instruction(self):
        with self.assertRaises(PermissionDenied):
            self.request(actor=self.fresh(self.u['sales']), supervisor_note='I am the boss')

    def test_a_coordinator_can_only_raise_requests_for_their_own_clients_but_a_supervisor_and_admin_for_any(self):
        sales_b = self.fresh(self.u['sales_b'])
        with self.assertRaises(PermissionDenied):
            self.request(actor=sales_b, client=self.client_obj)
        self.request(actor=self.fresh(self.supervisor), client=self.client_obj)
        self.request(actor=self.fresh(self.u['owner']), client=self.other_client)

    def test_the_staff_form_has_the_extra_fields(self):
        c = self.web(self.u['sales'])
        html = c.get(reverse('crm:studio_new_form', args=['creative']) + f'?client={self.client_obj.pk}').content.decode()
        for needle in ('Where did the request come from?', 'Who asked for it?', 'Internal note', 'Client'):
            self.assertIn(needle, html, needle)
        self.assertNotIn('Instructions for the team', html)                                  # only a supervisor sees that
        sup = self.web(self.supervisor).get(reverse('crm:studio_new_form', args=['creative'])).content.decode()
        self.assertIn('Instructions for the team', sup)
        self.assertIn('Assigned coordinator', sup)
        r = c.post(reverse('crm:studio_new_form', args=['creative']), {
            'client': self.client_obj.pk, 'source': 'meeting', 'requested_by': 'Asha at the showroom', 'title': 'Showroom banner',
            'description': 'A banner for the showroom opening on Friday', 'priority': 'normal', 'b_creative_type': 'Banner or hoarding', 'coordinator_note': 'Print size to be confirmed'})
        self.assertEqual(r.status_code, 302, r.content[:300])
        req = Requirement.objects.get(title='Showroom banner')
        self.assertEqual((req.source, req.on_behalf, req.requested_by_name), ('meeting', True, 'Asha at the showroom'))


# =========================================================== four kinds of note, never one open comment box

class NoteTests(RequirementCase):
    def setUp(self):
        super().setUp()
        self.req = self.request()
        self.task = self.req.tasks.get()
        svc.assign(self.task, self.designer, self.fresh(self.u['sales']))
        self.task.refresh_from_db()

    def test_each_kind_has_its_own_author_rule(self):
        sales, sup, des = self.fresh(self.u['sales']), self.fresh(self.supervisor), self.fresh(self.designer)
        svc.add_note(self.task, sales, 'coordinator', 'Client prefers blue over red')
        svc.add_note(self.task, sup, 'supervisor', 'Finish before noon and use the festival template')
        svc.add_note(self.task, des, 'production', 'Exporting at 2x for print')
        self.assertEqual(sorted(self.task.notes.values_list('kind', flat=True)), ['coordinator', 'production', 'supervisor'])
        with self.assertRaises(PermissionDenied):
            svc.add_note(self.task, sales, 'supervisor', 'I outrank everyone')
        with self.assertRaises(PermissionDenied):
            svc.add_note(self.task, des, 'coordinator', 'Client wants red')
        with self.assertRaises(PermissionDenied):
            svc.add_note(self.task, self.fresh(self.ads), 'production', 'Not my task')
        with self.assertRaises(PermissionDenied):
            svc.add_note(self.task, self.client_user, 'coordinator', 'From the client')
        with self.assertRaises(svc.WorkError):
            svc.add_note(self.task, sales, 'coordinator', ' ')
        with self.assertRaises(svc.WorkError):
            svc.add_note(self.task, sales, 'gossip', 'Not a kind')

    def test_notes_are_hidden_from_the_client_unless_explicitly_shared(self):
        sales = self.fresh(self.u['sales'])
        hidden = svc.add_note(self.task, sales, 'coordinator', 'Client is slow to pay, be careful')
        shared = svc.add_note(self.task, sales, 'coordinator', 'We will send a first draft tomorrow morning', share=True)
        c = self.web(self.client_user)
        html = c.get(reverse('crm:studio_detail', args=[self.task.pk])).content.decode()
        self.assertNotIn('slow to pay', html)
        self.assertIn('first draft tomorrow morning', html)
        self.assertEqual([n.pk for n in svc.notes_for(self.client_user, self.task)], [shared.pk])
        self.assertEqual({n.pk for n in svc.notes_for(sales, self.task)}, {hidden.pk, shared.pk})

    def test_supervisor_instructions_are_never_shared_with_the_client(self):
        n = svc.add_note(self.task, self.fresh(self.supervisor), 'supervisor', 'Escalate if the client replies late', share=True)
        self.assertEqual(n.shared, False)                                                     # a management direction stays internal
        self.assertNotIn('Escalate', self.web(self.client_user).get(reverse('crm:studio_detail', args=[self.task.pk])).content.decode())

    def test_a_note_leaves_a_history_and_an_edit_never_erases_the_old_one(self):
        sup = self.fresh(self.supervisor)
        first = svc.add_note(self.task, sup, 'supervisor', 'Deadline is Friday')
        second = svc.add_note(self.task, sup, 'supervisor', 'Deadline moved to Wednesday', replaces=first)
        self.assertEqual(second.replaces_id, first.pk)
        self.assertEqual(self.task.notes.count(), 2)
        self.assertEqual([n.pk for n in svc.notes_for(sup, self.task, current_only=True) if n.kind == 'supervisor'], [second.pk])
        self.assertTrue(self.task.events.filter(kind='note', summary__contains='Wednesday').exists())
        first.refresh_from_db()
        self.assertEqual(first.body, 'Deadline is Friday')                                    # still there, unchanged

    def test_the_specialist_acknowledges_and_responds_and_it_is_recorded(self):
        sup, des = self.fresh(self.supervisor), self.fresh(self.designer)
        note = svc.add_note(self.task, sup, 'supervisor', 'Use the festival template')
        self.assertTrue(Notification.objects.filter(user=self.designer, event_type='work_instruction').exists())
        self.assertEqual(svc.pending_acks(des).count(), 1)
        ack = svc.acknowledge(note, des, 'Understood, starting now')
        self.assertEqual((ack.user_id, ack.response), (des.pk, 'Understood, starting now'))
        self.assertEqual(svc.pending_acks(des).count(), 0)
        self.assertTrue(Notification.objects.filter(user=self.supervisor, event_type='work_ack').exists())
        self.assertTrue(self.task.events.filter(kind='ack', summary__contains='Understood').exists())
        with self.assertRaises(PermissionDenied):
            svc.acknowledge(note, self.fresh(self.ads), 'Not mine')                           # only people on the task
        again = svc.acknowledge(note, des, 'Second tap')
        self.assertEqual(again.pk, ack.pk)                                                     # one acknowledgement each

    def test_the_right_people_are_told_of_a_new_note(self):
        sales, sup, des = self.fresh(self.u['sales']), self.fresh(self.supervisor), self.fresh(self.designer)
        Notification.objects.all().delete()
        svc.add_note(self.task, sales, 'coordinator', 'Client prefers blue')
        self.assertTrue(Notification.objects.filter(user=self.designer, event_type='work_note').exists())
        self.assertFalse(Notification.objects.filter(user=self.u['sales'], event_type='work_note').exists())     # not told of their own note
        Notification.objects.all().delete()
        svc.add_note(self.task, des, 'production', 'Colour profile is CMYK')
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_note').exists())
        Notification.objects.all().delete()
        svc.add_note(self.task, sup, 'supervisor', 'Priority job')
        self.assertTrue(Notification.objects.filter(user=self.designer, event_type='work_instruction').exists())
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_instruction').exists())

    def test_the_note_forms_on_the_page_offer_only_what_the_person_may_write(self):
        def page(user):
            return self.web(user).get(reverse('crm:studio_detail', args=[self.task.pk])).content.decode()
        sales_html, sup_html, des_html = page(self.u['sales']), page(self.supervisor), page(self.designer)
        self.assertIn('Coordinator note', sales_html)
        self.assertNotIn('value="supervisor"', sales_html)
        self.assertIn('value="supervisor"', sup_html)
        self.assertIn('Production note', des_html)
        self.assertNotIn('value="coordinator"', des_html)
        r = self.web(self.designer).post(reverse('crm:studio_note', args=[self.task.pk]), {'kind': 'supervisor', 'body': 'Sneaky'})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(self.task.notes.filter(body='Sneaky').exists())
        self.web(self.supervisor).post(reverse('crm:studio_note', args=[self.task.pk]), {'kind': 'supervisor', 'body': 'From the page'})
        note = self.task.notes.get(body='From the page')
        self.web(self.designer).post(reverse('crm:studio_note_ack', args=[note.pk]), {'response': 'Got it'})
        self.assertTrue(note.acks.filter(user=self.designer, response='Got it').exists())


# =========================================================== the supervisor may step in at any stage

class SupervisorTests(RequirementCase):
    def setUp(self):
        super().setUp()
        self.task = self.request().tasks.get()
        self.sup = self.fresh(self.supervisor)

    def test_the_supervisor_sees_every_client_and_task(self):
        other = self.request(client=self.other_client, actor=self.other_user)
        ids = set(svc.tasks_for(self.sup).values_list('pk', flat=True))
        self.assertTrue({self.task.pk, other.tasks.get().pk} <= ids)
        self.assertEqual(self.web(self.supervisor).get(reverse('crm:studio_detail', args=[other.tasks.get().pk])).status_code, 200)

    def test_the_supervisor_can_do_everything_a_coordinator_can_without_asking_anyone(self):
        svc.set_instructions(self.task, self.sup, 'Poster with the new offer and the red logo', reason='Client call')
        svc.set_priority(self.task, self.sup, 'urgent', reason='Festival tomorrow')
        svc.set_deadline(self.task, self.sup, india.today() + timedelta(days=1), reason='Festival tomorrow')
        svc.assign(self.task, self.designer, self.sup)
        svc.transition(self.task, 'on_hold', self.sup, reason='Waiting for the logo')
        svc.resume(self.task, self.sup)
        self.task.refresh_from_db()
        self.assertEqual((self.task.priority, self.task.assignee_id), ('urgent', self.designer.pk))

    def test_the_supervisor_can_move_a_task_to_any_stage_with_a_reason_and_it_is_recorded(self):
        svc.assign(self.task, self.designer, self.sup)
        svc.transition(self.task, 'editing', self.sup)
        svc.upload_version(self.task, self.sup, photo('draft.jpg', color=(5, 5, 5)))
        svc.intervene(self.task, 'client_review', self.sup, reason='Client is waiting, sending the draft now')
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, 'client_review')
        self.assertTrue(self.task.versions.filter(kind='edit', client_visible=True).exists())      # the draft really was shared
        ev = self.task.events.filter(kind='intervention').get()
        self.assertEqual((ev.actor_id, ev.old_value, ev.new_value), (self.sup.pk, 'editing', 'client_review'))
        self.assertIn('Client is waiting', ev.reason)
        self.assertEqual(self.task.supervisor_id, self.sup.pk)
        svc.intervene(self.task, 'revision_in_progress', self.sup, reason='Fix the logo, client rang with a change')
        svc.intervene(self.task, 'on_hold', self.sup, reason='Client asked to wait a day')

    def test_an_intervention_needs_a_reason_and_keeps_the_rules_that_protect_the_work(self):
        with self.assertRaises(svc.WorkError):
            svc.intervene(self.task, 'ready', self.sup, reason='no')
        with self.assertRaises(svc.WorkError):
            svc.intervene(self.task, 'client_review', self.sup, reason='Send it to the client now')          # nothing was made yet
        with self.assertRaises(svc.WorkError):
            svc.intervene(self.task, 'internal_review', self.sup, reason='Check it internally now')
        with self.assertRaises(svc.WorkError):
            svc.intervene(self.task, 'nonsense', self.sup, reason='This is not a status')
        for who in (self.fresh(self.u['sales']), self.fresh(self.designer), self.client_user):
            with self.assertRaises(PermissionDenied):
                svc.intervene(self.task, 'on_hold', who, reason='I want to override this')

    def test_a_delivered_task_is_closed_even_to_a_supervisor_until_reopened_by_the_administrator(self):
        svc.assign(self.task, self.designer, self.sup)
        svc.transition(self.task, 'editing', self.sup)
        svc.upload_version(self.task, self.sup, photo('d.jpg', color=(6, 6, 6)), send_for_review=True)
        from .test_studio_delivery import pass_qa
        pass_qa(self.task, self.sup)
        svc.transition(self.task, 'client_review', self.sup)
        svc.transition(self.task, 'approved', self.sup, reason='Client approved on a call')
        svc.transition(self.task, 'delivered', self.sup)
        with self.assertRaises(svc.WorkError):
            svc.intervene(self.task, 'editing', self.sup, reason='Client wants another change')
        owner = self.fresh(self.u['owner'])
        svc.intervene(self.task, 'revision_requested', owner, reason='Client came back with a change after delivery')
        self.task.refresh_from_db()
        self.assertEqual((self.task.status, self.task.revision_count), ('revision_requested', 0))

    def test_the_supervisor_can_set_the_supervisor_and_reassign_the_coordinator(self):
        svc.set_supervisor(self.task, self.sup, self.sup)
        self.task.refresh_from_db()
        self.assertEqual(self.task.supervisor_id, self.sup.pk)
        svc.set_coordinator(self.task, self.fresh(self.u['sales']), self.sup, reason='Back to the account owner')

    def test_the_supervisor_page_shows_the_controls_and_others_do_not(self):
        c = self.web(self.supervisor)
        html = c.get(reverse('crm:studio_detail', args=[self.task.pk])).content.decode()
        self.assertIn('Step in', html)
        self.assertIn('Supervisor instruction', html)
        self.assertNotIn('Step in', self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[self.task.pk])).content.decode())
        r = c.post(reverse('crm:studio_action', args=[self.task.pk, 'intervene']), {'to': 'on_hold', 'reason': 'Waiting for the client logo'})
        self.assertEqual(r.status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, 'on_hold')
        r = self.web(self.u['sales']).post(reverse('crm:studio_action', args=[self.task.pk, 'intervene']), {'to': 'ready', 'reason': 'I would like to step in'})
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, 'on_hold')                                         # a coordinator cannot


# =========================================================== the right specialist for each kind of work

class SpecialistTests(RequirementCase):
    def test_each_category_offers_the_people_who_do_that_work(self):
        names = lambda cat: {u.username for u in svc.assignees_for(cat)}
        self.assertIn('designer1', names('creative'))
        self.assertIn('designer1', names('video'))
        self.assertNotIn('ads1', names('creative'))
        self.assertIn('ads1', names('advertisement'))
        self.assertIn('ads1', names('campaign'))
        self.assertNotIn('designer1', names('advertisement'))
        self.assertIn('editor1', names('photo_edit'))
        self.assertIn('designer1', names('photo_edit'))
        for cat in ('creative', 'video', 'advertisement', 'photo_edit', 'website', 'other'):
            self.assertIn('owner', names(cat), cat)                                           # the administrator can do any job
        for cat in ('website', 'other'):
            self.assertTrue({'designer1', 'ads1'} <= names(cat))

    def test_a_task_can_only_be_given_to_someone_who_does_that_kind_of_work(self):
        ad = self.request('advertisement', brief={'ad_objective': 'Sales', 'ad_platforms': ['Google Search'], 'promoted': 'Sarees', 'target_audience': 'Kerala'}).tasks.get()
        sales = self.fresh(self.u['sales'])
        with self.assertRaises(svc.WorkError):
            svc.assign(ad, self.designer, sales)
        svc.assign(ad, self.ads, sales)
        ad.refresh_from_db()
        self.assertEqual(ad.status, 'assigned')
        poster = self.request().tasks.get()
        with self.assertRaises(svc.WorkError):
            svc.assign(poster, self.ads, sales)
        svc.assign(poster, self.designer, sales)

    def test_the_specialists_see_only_their_own_work_and_the_queue_shows_it(self):
        poster = self.request().tasks.get()
        ad = self.request('advertisement', brief={'ad_objective': 'Sales', 'ad_platforms': ['YouTube'], 'promoted': 'Sarees', 'target_audience': 'Kerala'}).tasks.get()
        sales = self.fresh(self.u['sales'])
        svc.assign(poster, self.designer, sales)
        svc.assign(ad, self.ads, sales)
        self.assertEqual(list(svc.tasks_for(self.fresh(self.designer))), [poster])
        self.assertEqual(list(svc.tasks_for(self.fresh(self.ads))), [ad])
        self.assertIn(poster.number, self.web(self.designer).get(reverse('crm:studio_home')).content.decode())
        self.assertNotIn(ad.number, self.web(self.designer).get(reverse('crm:studio_home')).content.decode())
        self.assertEqual(self.web(self.designer).get(reverse('crm:studio_detail', args=[ad.pk])).status_code, 404)

    def test_the_specialist_works_the_task_through_to_internal_review(self):
        poster = self.request().tasks.get()
        sales, des = self.fresh(self.u['sales']), self.fresh(self.designer)
        svc.assign(poster, des, sales)
        svc.transition(poster, 'editing', des)
        svc.upload_version(poster, des, photo('poster-v1.jpg', color=(0, 90, 0)), note='first draft', send_for_review=True)
        poster.refresh_from_db()
        self.assertEqual(poster.status, 'internal_review')
        from .test_studio_delivery import pass_qa
        pass_qa(poster, sales)
        svc.transition(poster, 'client_review', sales)
        svc.approve(poster, self.client_user)
        svc.transition(poster, 'delivered', sales)

    def test_the_labels_say_what_the_person_does(self):
        self.assertEqual(svc.assignee_label('photo_edit'), 'Editor')
        self.assertEqual(svc.assignee_label('creative'), 'Designer')
        self.assertEqual(svc.assignee_label('advertisement'), 'Ads expert')
        html = self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[self.request('advertisement', brief={'ad_objective': 'Sales', 'ad_platforms': ['YouTube'], 'promoted': 'x y z', 'target_audience': 'Kerala'}).tasks.get().pk])).content.decode()
        self.assertIn('Ads expert', html)


# =========================================================== the coordinator checks the request first

class CoordinatorReviewTests(RequirementCase):
    def test_a_request_can_be_reviewed_before_it_is_assigned(self):
        task = self.request().tasks.get()
        sales = self.fresh(self.u['sales'])
        svc.transition(task, 'coordinator_review', sales)
        task.refresh_from_db()
        self.assertEqual(task.status, 'coordinator_review')
        self.assertEqual(task.client_label, 'Being checked')
        svc.transition(task, 'ready', sales)
        svc.assign(task, self.designer, sales)
        task.refresh_from_db()
        self.assertEqual(task.status, 'assigned')

    def test_a_missing_detail_sends_it_back_to_the_client_with_a_question(self):
        task = self.request().tasks.get()
        sales = self.fresh(self.u['sales'])
        svc.transition(task, 'coordinator_review', sales)
        svc.transition(task, 'clarification', sales, reason='Please send the logo file and the offer end date')
        self.assertTrue(Notification.objects.filter(user=self.client_user, event_type='work_question').exists())
        svc.comment(task, self.client_user, 'Logo attached on WhatsApp, offer ends 5 November')
        task.refresh_from_db()
        self.assertEqual(task.status, 'new')

    def test_the_review_buttons_appear_for_a_new_request(self):
        task = self.request().tasks.get()
        html = self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[task.pk])).content.decode()
        self.assertIn('Check the request', html)
        self.web(self.u['sales']).post(reverse('crm:studio_action', args=[task.pk, 'review_start']))
        task.refresh_from_db()
        self.assertEqual(task.status, 'coordinator_review')
        html = self.web(self.u['sales']).get(reverse('crm:studio_detail', args=[task.pk])).content.decode()
        self.assertIn('Ready for assignment', html)

    def test_the_new_statuses_are_in_the_lists_and_counts(self):
        task = self.request().tasks.get()
        svc.transition(task, 'coordinator_review', self.fresh(self.u['sales']))
        c = svc.counts_for(self.fresh(self.u['sales']))
        self.assertEqual(c['coordinator_review'], 1)
        html = self.web(self.u['sales']).get(reverse('crm:studio_home')).content.decode()
        self.assertIn('Under coordinator review', html)


# =========================================================== the administrator does everything, again

class AdminCoversPhaseTwoTests(RequirementCase):
    def test_the_administrator_can_do_every_new_step_as_each_role(self):
        owner = self.fresh(self.u['owner'])
        req = self.request(actor=owner, client=self.other_client, source='call', requested_by='Omar on the phone', supervisor_note='Top priority')
        task = req.tasks.get()
        self.assertEqual((req.on_behalf, task.supervisor_id), (True, owner.pk))
        svc.add_note(task, owner, 'coordinator', 'Client prefers blue')
        svc.add_note(task, owner, 'supervisor', 'Finish today')
        svc.transition(task, 'coordinator_review', owner)
        svc.transition(task, 'ready', owner)
        svc.assign(task, owner, owner)                                                          # to themselves
        svc.add_note(task, owner, 'production', 'Working on it now')
        svc.transition(task, 'editing', owner)
        svc.upload_version(task, owner, photo('own.jpg', color=(2, 2, 2)), send_for_review=True)
        svc.intervene(task, 'client_review', owner, reason='Sending it now')
        svc.approve(task, owner, reason='Omar approved on a call')
        svc.transition(task, 'delivered', owner)
        note = task.notes.filter(kind='supervisor').last()
        svc.acknowledge(note, owner, 'Done')
        task.refresh_from_db()
        self.assertEqual(task.status, 'delivered')
        for page in (reverse('crm:studio_new'), reverse('crm:studio_new_form', args=['video']), reverse('crm:studio_brief_settings'), reverse('crm:studio_detail', args=[task.pk])):
            self.assertEqual(self.web(owner).get(page).status_code, 200, page)

    def test_a_superuser_with_no_role_can_use_the_new_pages_too(self):
        root = get_user_model().objects.create_superuser('root2', 'root2@example.test', PASSWORD)
        req = self.request(actor=root, client=self.client_obj, supervisor_note='Root note')
        self.assertEqual(self.web(root).get(reverse('crm:studio_detail', args=[req.tasks.get().pk])).status_code, 200)
        self.assertEqual(self.web(root).get(reverse('crm:studio_brief_settings')).status_code, 200)


# =========================================================== roles, the rename, and older behaviour that must not change

class RolesAndCompatibilityTests(RequirementCase):
    def test_the_new_roles_exist_with_the_right_reach(self):
        sup = Role.objects.get(code='studio_supervisor').grants
        self.assertEqual(sup['studio']['override'], 'company')
        self.assertEqual(sup['studio']['approve'], 'company')
        self.assertEqual(sup['clients']['view'], 'company')
        for code in ('creative_specialist', 'ads_expert'):
            g = Role.objects.get(code=code).grants['studio']
            self.assertEqual(g, {'view': 'own', 'edit': 'own'}, code)
        self.assertNotIn('override', Role.objects.get(code='sales_manager').grants['studio'])

    def test_the_old_photo_flow_is_untouched(self):
        t = self.tasks(self.submit(n=1))[0]
        self.assertEqual((t.category, t.number), ('photo_edit', 'IMG-0001'))
        svc.assign(t, self.editor, self.u['sales'])
        t.refresh_from_db()
        self.assertEqual(t.status, 'assigned')

    def test_the_internal_instruction_that_used_to_be_a_field_is_now_a_coordinator_note(self):
        t = self.tasks(self.submit(n=1))[0]
        svc.set_instructions(t, self.fresh(self.u['sales']), 'Skin tone must stay natural', internal=True)
        n = t.notes.get(kind='coordinator')
        self.assertIn('Skin tone', n.body)
        self.assertNotIn('Skin tone', self.web(self.client_user).get(reverse('crm:studio_detail', args=[t.pk])).content.decode())
