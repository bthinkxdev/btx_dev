"""Phase 3 of the studio: client packages, revision limits, work that goes past a package, and videos and documents (sent straight to the
bucket when there is one)."""
from __future__ import annotations

import json
from io import StringIO
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse

from crm.core import permissions
from crm.models import Notification, WorkExtra, WorkPackage, WorkVersion
from crm.modules.studio import packages
from crm.modules.studio import services as svc
from crm.modules.studio import storage

from .test_studio import photo
from .test_studio_requirements import RequirementCase


def mp4(name='cut.mp4', extra=2048):
    return SimpleUploadedFile(name, b'\x00\x00\x00\x18ftypmp42' + b'\x00' * extra, content_type='video/mp4')


def pdf(name='brief.pdf'):
    return SimpleUploadedFile(name, b'%PDF-1.4\n' + b'0' * 200, content_type='application/pdf')


def pass_qa(task, actor):
    """Tick every quality check on the latest version, as a reviewer would."""
    from crm.modules.studio import release
    return release.record_qa(task, actor, {i.pk: (True, '') for i in release.items_for(task.category)})


class FakeS3:
    """Stands in for the bucket: records what is asked of it. Nothing leaves the test."""
    name = 's3'

    def __init__(self):
        self.objects, self.deleted, self.posted = {}, [], []

    def presign_post(self, key, content_type, max_bytes):
        self.posted.append((key, content_type, max_bytes))
        return {'url': 'https://bucket.example.test/', 'fields': {'key': key, 'Content-Type': content_type}}

    def head(self, key):
        data = self.objects.get(key)
        return None if data is None else {'size': len(data), 'type': '', 'start': data[:16]}

    def delete(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)

    def signed_url(self, key, filename='', content_type='', download=False):
        return f'https://signed.example.test/{key}'

    def put(self, key, data, content_type):
        self.objects[key] = data

    def exists(self, key):
        return key in self.objects


BRIEFS = {'creative': {'creative_type': 'Poster'}, 'video': {'video_type': 'Reel or short video', 'video_objective': 'Showroom'},
          'advertisement': {'ad_objective': 'Sales', 'promoted': 'Sarees', 'target_audience': 'Women 25 to 45 in Kochi', 'ad_platforms': ['Google Search']},
          'campaign': {'campaign_goal': 'Launch the festive range', 'campaign_period': 'January 2030'}}


class DeliveryBase(RequirementCase):
    def package(self, category='creative', monthly=0, revisions=2, **kw):
        return packages.save_package(actor=self.u['owner'], client=self.client_obj, category=category, monthly_quantity=monthly,
                                     revisions_included=revisions, unlimited_revisions=revisions is None, **kw)

    def extras(self, **kw):
        return list(WorkExtra.objects.filter(**kw).order_by('id'))

    def working(self, category='creative'):
        """A request for the kind of work that is assigned and in progress. Returns (task, assignee)."""
        task = self.request(category, brief=BRIEFS[category]).tasks.get()
        who = self.designer if category in ('creative', 'video') else self.ads
        svc.assign(task, who, self.u['sales'])
        svc.transition(task, 'editing', self.fresh(who))
        task.refresh_from_db()
        return task, self.fresh(who)

    def one_round(self, task, editor, say='Please change the colour'):
        """The client asks for changes and the specialist sends a new version to the client."""
        svc.request_revision(task, self.client_user, say)
        svc.transition(task, 'revision_in_progress', editor)
        svc.upload_version(task, editor, photo(f'r{task.revision_count}.jpg', color=(task.revision_count * 20, 90, 10)), send_for_review=True)
        svc.transition(task, 'client_review', self.u['sales'])
        task.refresh_from_db()


# =========================================================== packages and what goes past them

class PackageTests(DeliveryBase):
    def test_a_client_without_a_package_is_never_checked(self):
        for _ in range(3):
            self.request()
        self.assertEqual(WorkExtra.objects.count(), 0)

    def test_requests_within_the_monthly_allowance_are_not_flagged_and_the_next_one_is(self):
        self.package('creative', monthly=2)
        self.request(), self.request()
        self.assertEqual(WorkExtra.objects.count(), 0)
        third = self.request().tasks.get()
        (x,) = self.extras(task=third)
        self.assertEqual((x.kind, x.status), ('quota', 'pending'))
        self.assertIn('3 of 2', x.detail)

    def test_a_package_with_no_limit_never_flags_the_number_of_requests(self):
        self.package('creative', monthly=0)
        for _ in range(4):
            self.request()
        self.assertEqual(WorkExtra.objects.count(), 0)

    def test_a_kind_of_work_the_package_does_not_cover_is_flagged(self):
        self.package('creative', monthly=5)
        task = self.request('video', brief={'video_type': 'Reel or short video', 'video_objective': 'Showroom'}).tasks.get()
        (x,) = self.extras(task=task)
        self.assertEqual(x.kind, 'no_package')

    def test_cancelled_and_removed_requests_do_not_use_up_the_allowance(self):
        self.package('creative', monthly=1)
        first = self.request().tasks.get()
        svc.transition(first, 'cancelled', self.u['sales'], reason='Client changed their mind')
        second = self.request().tasks.get()
        self.assertEqual(self.extras(task=second), [])
        usage = packages.usage(packages.package_for(self.client_obj, 'creative'))
        self.assertEqual((usage['used'], usage['over']), (1, 0))

    def test_another_clients_work_does_not_count(self):
        self.package('creative', monthly=1)
        svc.create_requirement(client=self.other_client, actor=self.other_user, category='creative', title='Their poster',
                               description='A poster for the sale this week', brief={'creative_type': 'Poster'})
        self.assertEqual(WorkExtra.objects.count(), 0)

    def test_photo_batches_are_checked_per_photo(self):
        self.package('photo_edit', monthly=2)
        requirement = self.submit(n=4)
        tasks = self.tasks(requirement)
        flagged = {x.task_id for x in WorkExtra.objects.all()}
        self.assertEqual(flagged, {tasks[2].pk, tasks[3].pk})
        self.assertEqual(Notification.objects.filter(event_type='work_extra', user=self.u['sales']).count(), 1)   # one message for the batch

    def test_checking_twice_raises_nothing_new(self):
        self.package('creative', monthly=1)
        self.request()
        task = self.request().tasks.get()
        packages.check_new([task])
        packages.check_new([task])
        self.assertEqual(len(self.extras(task=task)), 1)

    def test_a_flag_tells_the_coordinator_and_the_supervisor_and_never_the_client(self):
        self.package('creative', monthly=1)
        self.request()
        self.request()
        self.assertTrue(Notification.objects.filter(user=self.u['sales'], event_type='work_extra').exists())
        self.assertTrue(Notification.objects.filter(user=self.supervisor, event_type='work_extra').exists())
        self.assertFalse(Notification.objects.filter(user=self.client_user, event_type='work_extra').exists())

    def test_a_package_only_applies_between_its_dates(self):
        from datetime import timedelta
        from crm.core import india
        self.package('creative', monthly=1, ends_on=india.today() - timedelta(days=1))
        self.request(), self.request()
        # the only package has ended, so the client has no live package for this work: that is a flag, not a pass
        self.assertEqual({x.kind for x in WorkExtra.objects.all()}, {'no_package'})


class RevisionLimitTests(DeliveryBase):
    def test_revisions_inside_the_package_are_not_flagged_and_the_one_after_is(self):
        self.package('photo_edit', revisions=1)
        (task,) = self.tasks(self.submit(n=1))
        task = self.to_client(task)
        svc.request_revision(task, self.client_user, 'Make the logo bigger')
        self.assertEqual(WorkExtra.objects.filter(kind='revision').count(), 0)
        task.refresh_from_db()
        svc.transition(task, 'revision_in_progress', self.editor)
        svc.upload_version(task, self.editor, photo('r1.jpg', color=(1, 2, 3)), send_for_review=True)
        svc.transition(task, 'client_review', self.u['sales'])
        svc.request_revision(task, self.client_user, 'Now make it smaller')
        (x,) = self.extras(kind='revision')
        self.assertEqual((x.sequence, x.status), (2, 'pending'))
        self.assertIn('includes 1', x.detail)
        task.refresh_from_db()
        self.assertEqual(task.status, 'revision_requested')                   # the client is never refused

    def test_unlimited_revisions_are_never_flagged(self):
        self.package('photo_edit', revisions=None)
        (task,) = self.tasks(self.submit(n=1))
        task = self.to_client(task)
        for i in range(3):
            self.one_round(task, self.editor, f'Change number {i + 1}')
        self.assertEqual(WorkExtra.objects.count(), 0)

    def test_revisions_left_is_worked_out_from_the_package(self):
        self.package('photo_edit', revisions=2)
        (task,) = self.tasks(self.submit(n=1))
        self.assertEqual(packages.revisions_left(task), 2)
        task = self.to_client(task)
        svc.request_revision(task, self.client_user, 'Brighter please')
        task.refresh_from_db()
        self.assertEqual(packages.revisions_left(task), 1)

    def test_no_package_means_no_revision_check(self):
        (task,) = self.tasks(self.submit(n=1))
        task = self.to_client(task)
        for i in range(4):
            self.one_round(task, self.editor, f'Change number {i + 1}')
        self.assertEqual(WorkExtra.objects.count(), 0)
        self.assertIsNone(packages.revisions_left(task))


class DecisionTests(DeliveryBase):
    def flagged(self):
        self.package('creative', monthly=1)
        self.request()
        task = self.request().tasks.get()
        return task, self.extras(task=task)[0]

    def test_a_coordinator_decides_and_it_is_on_the_record(self):
        task, x = self.flagged()
        packages.decide(x, self.u['sales'], 'chargeable', 'Third poster this month')
        x.refresh_from_db()
        self.assertEqual((x.status, x.decided_by_id, x.decision_note), ('chargeable', self.u['sales'].pk, 'Third poster this month'))
        self.assertTrue(task.events.filter(kind='extra_decision').exists())
        packages.decide(x, self.u['sales'], 'included', 'Goodwill')
        x.refresh_from_db()
        self.assertEqual(x.status, 'included')

    def test_a_supervisor_and_an_administrator_can_decide(self):
        for who in (self.fresh(self.supervisor), self.u['owner']):
            task, x = self.flagged()
            packages.decide(x, who, 'included')
            x.refresh_from_db()
            self.assertEqual(x.status, 'included')
            WorkExtra.objects.all().delete()
            WorkPackage.objects.all().delete()

    def test_a_specialist_or_a_client_cannot_decide(self):
        task, x = self.flagged()
        svc.assign(task, self.designer, self.u['sales'])
        for who in (self.fresh(self.designer), self.client_user, self.other_user):
            with self.assertRaises(PermissionDenied):
                packages.decide(x, who, 'included')
        x.refresh_from_db()
        self.assertEqual(x.status, 'pending')

    def test_only_the_two_answers_are_accepted(self):
        _, x = self.flagged()
        with self.assertRaises(svc.WorkError):
            packages.decide(x, self.u['sales'], 'maybe')

    def test_the_decision_is_made_from_the_task_page(self):
        task, x = self.flagged()
        self.login('sales')
        page = self.client.get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertContains(page, 'Outside the package')
        r = self.client.post(reverse('crm:studio_action', args=[task.pk, 'extra']), {'extra': x.pk, 'decision': 'chargeable', 'note': 'Bill it'})
        self.assertEqual(r.status_code, 302)
        x.refresh_from_db()
        self.assertEqual(x.status, 'chargeable')

    def test_the_client_never_sees_that_work_is_outside_the_package(self):
        task, x = self.flagged()
        page = self.web(self.client_user).get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Outside the package')
        self.assertNotContains(page, x.detail)
        r = self.web(self.client_user).post(reverse('crm:studio_action', args=[task.pk, 'extra']), {'extra': x.pk, 'decision': 'included'})
        x.refresh_from_db()
        self.assertEqual(x.status, 'pending')
        self.assertEqual(r.status_code, 403)

    def test_the_studio_home_lists_what_needs_a_decision(self):
        task, _ = self.flagged()
        self.login('sales')
        page = self.client.get(reverse('crm:studio_home'))
        self.assertContains(page, 'Outside the package')
        self.assertContains(page, task.number)


class PackagePageTests(DeliveryBase):
    def test_an_administrator_adds_edits_and_switches_off_a_package(self):
        self.login('owner')
        self.assertEqual(self.client.get(reverse('crm:studio_packages')).status_code, 200)
        r = self.client.post(reverse('crm:studio_packages'), {'client': self.client_obj.pk, 'category': 'video', 'monthly_quantity': '4',
                                                              'revisions_included': '3', 'title': 'Gold'})
        self.assertEqual(r.status_code, 302)
        p = WorkPackage.objects.get(client=self.client_obj, category='video')
        self.assertEqual((p.monthly_quantity, p.revisions_included, p.title, p.is_active), (4, 3, 'Gold', True))
        self.client.post(reverse('crm:studio_packages'), {'package': p.pk, 'client': self.client_obj.pk, 'category': 'video', 'monthly_quantity': '6',
                                                          'unlimited_revisions': '1'})
        p.refresh_from_db()
        self.assertEqual((p.monthly_quantity, p.revisions_included), (6, None))
        self.client.post(reverse('crm:studio_packages'), {'do': 'off', 'package': p.pk, 'client': self.client_obj.pk})
        p.refresh_from_db()
        self.assertFalse(p.is_active)

    def test_a_second_active_package_for_the_same_work_is_refused(self):
        self.package('creative', monthly=3)
        with self.assertRaises(svc.WorkError):
            self.package('creative', monthly=5)
        self.assertEqual(WorkPackage.objects.filter(client=self.client_obj, category='creative').count(), 1)

    def test_bad_numbers_and_dates_are_refused(self):
        for kw in ({'monthly_quantity': 'many'}, {'monthly_quantity': 999999}, {'revisions_included': 500}):
            with self.assertRaises(svc.WorkError):
                packages.save_package(actor=self.u['owner'], client=self.client_obj, category='creative', **kw)
        from datetime import date
        with self.assertRaises(svc.WorkError):
            packages.save_package(actor=self.u['owner'], client=self.client_obj, category='creative', starts_on=date(2026, 5, 2), ends_on=date(2026, 5, 1))

    def test_only_those_who_configure_may_change_packages(self):
        with self.assertRaises(PermissionDenied):
            packages.save_package(actor=self.fresh(self.designer), client=self.client_obj, category='creative')
        self.login('sales')                                                   # a coordinator may look but not change
        self.assertEqual(self.client.get(reverse('crm:studio_packages')).status_code, 200)
        self.client.post(reverse('crm:studio_packages'), {'client': self.client_obj.pk, 'category': 'creative', 'monthly_quantity': '1'})
        self.assertFalse(WorkPackage.objects.exists())

    def test_a_client_cannot_open_the_page(self):
        self.assertEqual(self.web(self.client_user).get(reverse('crm:studio_packages')).status_code, 403)

    def test_the_page_shows_how_much_of_the_month_is_used(self):
        self.package('creative', monthly=2)
        self.request(), self.request(), self.request()
        self.login('owner')
        page = self.client.get(reverse('crm:studio_packages'))
        self.assertContains(page, '3 of 2')
        self.assertContains(page, '1 over')


# =========================================================== videos and documents

class FileTypeTests(DeliveryBase):
    def test_what_is_accepted_is_decided_by_the_extension_and_the_first_bytes(self):
        self.assertEqual(storage.check_big('cut.MP4', 100, direct=True), ('video/mp4', 'mp4'))
        self.assertEqual(storage.check_big('plan.docx', 100, direct=False)[1], 'docx')
        for bad in ('virus.exe', 'page.html', 'script.js', 'noextension', 'photo.svg'):
            with self.assertRaises(storage.WorkFileError, msg=bad):
                storage.check_big(bad, 100, direct=True)
        with self.assertRaises(storage.WorkFileError):
            storage.check_big('empty.pdf', 0, direct=True)
        self.assertTrue(storage.looks_right('mp4', b'\x00\x00\x00\x18ftypmp42'))
        self.assertFalse(storage.looks_right('mp4', b'<html>not a video'))
        self.assertFalse(storage.looks_right('pdf', b'MZ\x90\x00'))
        self.assertFalse(storage.looks_right('docx', b'%PDF-1.4'))

    def test_limits_differ_for_videos_and_documents_and_without_a_bucket(self):
        with self.settings(CRM_VIDEO_MAX_MB=100, CRM_DOC_MAX_MB=10, CRM_SERVER_UPLOAD_MB=5):
            storage.check_big('a.mp4', 99 * 1024 * 1024, direct=True)
            with self.assertRaises(storage.WorkFileError):
                storage.check_big('a.mp4', 101 * 1024 * 1024, direct=True)
            with self.assertRaises(storage.WorkFileError):
                storage.check_big('a.pdf', 11 * 1024 * 1024, direct=True)
            with self.assertRaises(storage.WorkFileError):
                storage.check_big('a.mp4', 6 * 1024 * 1024, direct=False)       # through the CRM the web server's limit applies


class ServerUploadTests(DeliveryBase):
    def test_the_specialist_delivers_a_video_through_the_crm_when_there_is_no_bucket(self):
        task, who = self.working('video')
        v = svc.upload_version(task, who, mp4(), note='First cut', send_for_review=True)
        self.assertEqual((v.kind, v.media, v.mime_type, v.thumb_key, v.is_image), ('edit', 'video', 'video/mp4', '', False))
        self.assertEqual((v.original_name, v.label, v.client_visible, v.draft), ('cut.mp4', 'Draft 1', False, 1))
        self.assertTrue(storage.get_storage().exists(v.storage_key))
        task.refresh_from_db()
        self.assertEqual(task.status, 'internal_review')

    def test_a_file_that_is_not_what_it_says_is_refused_and_nothing_is_stored(self):
        task, who = self.working('video')
        before = task.versions.count()
        with self.assertRaises(storage.WorkFileError):
            svc.upload_version(task, who, SimpleUploadedFile('cut.mp4', b'this is only text, not a video at all', content_type='video/mp4'))
        with self.assertRaises(storage.WorkFileError):
            svc.upload_version(task, who, SimpleUploadedFile('run.exe', b'MZ\x90\x00' + b'0' * 100))
        self.assertEqual(task.versions.count(), before)

    def test_a_coordinator_adds_a_document_as_a_reference_the_team_sees_but_the_client_does_not(self):
        task = self.request('website', brief={'website_work': 'A new page', 'website_details': 'Add an offers page'}).tasks.get()
        v = svc.upload_version(task, self.u['sales'], pdf('sitemap.pdf'), kind='reference', note='The old sitemap')
        self.assertEqual((v.media, v.client_visible), ('document', False))
        self.assertEqual([x.pk for x in svc.versions_for(self.client_user, task)], [])
        self.assertEqual(len(svc.versions_for(self.u['sales'], task)), 1)

    def test_the_client_adds_their_own_reference_and_can_see_it_again(self):
        task = self.request('creative').tasks.get()
        v = svc.upload_version(task, self.client_user, pdf('brand-guide.pdf'), kind='reference')
        self.assertEqual((v.kind, v.client_visible), ('reference', True))
        self.assertEqual([x.pk for x in svc.versions_for(self.client_user, task)], [v.pk])
        ev = task.events.filter(kind='version').latest('id')
        self.assertEqual(ev.visibility, 'client')                             # the client sees their own addition in the timeline
        told = set(Notification.objects.filter(event_type='work_reference').values_list('user_id', flat=True))
        self.assertEqual(told, {self.u['sales'].pk})                          # nobody is assigned yet: the coordinator is told

    def test_a_client_cannot_add_finished_work_or_touch_another_clients_task(self):
        task = self.request('creative').tasks.get()
        with self.assertRaises(PermissionDenied):
            svc.upload_version(task, self.client_user, mp4(), kind='edit')
        with self.assertRaises(PermissionDenied):
            svc.upload_version(task, self.other_user, pdf(), kind='reference')

    def test_a_client_cannot_add_to_a_delivered_or_cancelled_task(self):
        task = self.request('creative').tasks.get()
        svc.transition(task, 'cancelled', self.u['sales'], reason='No longer needed')
        with self.assertRaises(PermissionDenied):
            svc.upload_version(task, self.client_user, pdf(), kind='reference')

    def test_finished_work_only_while_it_is_being_made(self):
        task = self.request('video', brief={'video_type': 'Reel or short video', 'video_objective': 'Showroom'}).tasks.get()
        svc.assign(task, self.designer, self.u['sales'])
        with self.assertRaises(svc.WorkError):
            svc.upload_version(task, self.fresh(self.designer), mp4())          # assigned, not started

    def test_a_video_is_played_with_range_support_and_has_no_thumbnail(self):
        task, who = self.working('video')
        v = svc.upload_version(task, who, mp4(extra=4000))
        self.login('sales')
        full = self.client.get(reverse('crm:studio_file', args=[v.pk]))
        self.assertEqual((full.status_code, full['Accept-Ranges']), (200, 'bytes'))
        part = self.client.get(reverse('crm:studio_file', args=[v.pk]), HTTP_RANGE='bytes=0-99')
        self.assertEqual((part.status_code, len(part.content)), (206, 100))
        self.assertEqual(self.client.get(reverse('crm:studio_thumb', args=[v.pk])).status_code, 404)
        dl = self.client.get(reverse('crm:studio_file', args=[v.pk]) + '?dl=1')
        self.assertIn('attachment', dl['Content-Disposition'])

    def test_a_video_never_becomes_a_picture_thumbnail(self):
        task, who = self.working('video')
        svc.upload_version(task, who, mp4())
        row = svc.with_thumbs(svc.tasks_for(self.u['owner']).filter(pk=task.pk), self.u['owner']).get()
        self.assertIsNone(row.thumb_id)
        self.login('owner')
        self.assertEqual(self.client.get(reverse('crm:studio_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('crm:studio_home')).status_code, 200)

    def test_the_task_page_shows_a_player_and_a_document_card(self):
        task, who = self.working('video')
        svc.upload_version(task, who, mp4())
        svc.upload_version(task, self.u['sales'], pdf('script.pdf'), kind='reference')
        self.login('sales')
        page = self.client.get(reverse('crm:studio_detail', args=[task.pk]))
        self.assertContains(page, '<video')
        self.assertContains(page, 'script.pdf')
        self.assertContains(page, 'Add a file')
        self.assertContains(page, 'bigupload.js')

    def test_the_upload_form_posts_a_video_the_usual_way(self):
        task, who = self.working('video')
        self.client.force_login(who)
        r = self.client.post(reverse('crm:studio_action', args=[task.pk, 'upload']), {'file': mp4(), 'kind': 'edit', 'note': 'v1'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(task.versions.filter(mime_type='video/mp4').count(), 1)


class DirectUploadTests(DeliveryBase):
    def setUp(self):
        super().setUp()
        self.s3 = FakeS3()
        patcher = mock.patch.object(storage, 'get_storage', return_value=self.s3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def begin(self, who, task, name='cut.mp4', size=5000, kind='edit'):
        c = self.web(who)
        r = c.post(reverse('crm:studio_upload_begin', args=[task.pk]), {'name': name, 'size': size, 'kind': kind})
        return c, r

    def test_the_browser_gets_a_one_time_form_for_the_bucket(self):
        task, who = self.working('video')
        _, r = self.begin(who, task)
        out = r.json()
        self.assertEqual((r.status_code, out['mode']), (200, 's3'))
        self.assertEqual(out['url'], 'https://bucket.example.test/')
        self.assertEqual(out['fields']['Content-Type'], 'video/mp4')
        key, ctype, limit = self.s3.posted[0]
        self.assertTrue(key.startswith(f'client-{task.client_id}/task-{task.pk}/'))
        self.assertEqual(limit, storage.max_big_bytes('mp4'))                 # the bucket itself enforces the size

    def test_the_whole_direct_upload_adds_a_version_once(self):
        task, who = self.working('video')
        c, r = self.begin(who, task)
        out = r.json()
        self.s3.objects[out['fields']['key']] = b'\x00\x00\x00\x18ftypmp42' + b'0' * 3000          # the browser's upload landed
        done = c.post(reverse('crm:studio_upload_finish', args=[task.pk]), {'token': out['token'], 'note': 'First cut', 'send_for_review': '1'})
        self.assertEqual((done.status_code, done.json()['ok']), (200, True))
        v = task.versions.get(kind='edit')
        self.assertEqual((v.media, v.size, v.original_name, v.storage_key), ('video', 3012, 'cut.mp4', out['fields']['key']))
        task.refresh_from_db()
        self.assertEqual(task.status, 'internal_review')
        again = c.post(reverse('crm:studio_upload_finish', args=[task.pk]), {'token': out['token']})
        self.assertEqual(again.status_code, 200)
        self.assertEqual(task.versions.filter(kind='edit').count(), 1)       # pressing twice adds nothing

    def test_a_file_that_never_arrived_is_not_added(self):
        task, who = self.working('video')
        c, r = self.begin(who, task)
        done = c.post(reverse('crm:studio_upload_finish', args=[task.pk]), {'token': r.json()['token']})
        self.assertEqual(done.status_code, 400)
        self.assertIn('did not arrive', done.json()['error'])
        self.assertEqual(task.versions.filter(kind='edit').count(), 0)

    def test_a_file_that_is_not_what_it_says_is_checked_after_it_arrives_and_removed(self):
        task, who = self.working('video')
        c, r = self.begin(who, task)
        out = r.json()
        self.s3.objects[out['fields']['key']] = b'<html>this is not a video</html>'
        done = c.post(reverse('crm:studio_upload_finish', args=[task.pk]), {'token': out['token']})
        self.assertEqual(done.status_code, 400)
        self.assertIn(out['fields']['key'], self.s3.deleted)
        self.assertEqual(task.versions.filter(kind='edit').count(), 0)

    def test_an_oversize_file_is_refused_before_a_form_is_given(self):
        task, who = self.working('video')
        with self.settings(CRM_VIDEO_MAX_MB=1):
            _, r = self.begin(who, task, size=5 * 1024 * 1024)
        self.assertEqual(r.status_code, 400)
        self.assertIn('larger than 1 MB', r.json()['error'])
        self.assertEqual(self.s3.posted, [])

    def test_a_wrong_type_is_refused_before_a_form_is_given(self):
        task, who = self.working('video')
        _, r = self.begin(who, task, name='run.exe')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.s3.posted, [])

    def test_nobody_gets_a_form_for_a_task_they_may_not_change(self):
        task, who = self.working('video')
        _, r = self.begin(self.client_user, task, kind='edit')
        self.assertEqual(r.status_code, 403)
        _, r = self.begin(self.other_user, task, kind='reference')
        self.assertEqual(r.status_code, 404)                                  # another client's task does not even exist for them
        _, r = self.begin(self.fresh(self.ads), task)
        self.assertEqual(r.status_code, 404)

    def test_a_form_given_to_one_person_cannot_be_finished_by_another(self):
        task, who = self.working('video')
        _, r = self.begin(who, task)
        out = r.json()
        self.s3.objects[out['fields']['key']] = b'\x00\x00\x00\x18ftypmp42' + b'0' * 50
        other = self.web(self.u['sales'])
        done = other.post(reverse('crm:studio_upload_finish', args=[task.pk]), {'token': out['token']})
        self.assertEqual(done.status_code, 403)
        forged = self.web(who).post(reverse('crm:studio_upload_finish', args=[task.pk]), {'token': out['token'] + 'x'})
        self.assertEqual(forged.status_code, 400)
        self.assertEqual(task.versions.filter(kind='edit').count(), 0)

    def test_a_form_for_one_task_cannot_be_used_on_another(self):
        task, who = self.working('video')
        second = self.request('video', brief={'video_type': 'Reel or short video', 'video_objective': 'Showroom'}).tasks.get()
        svc.assign(second, who, self.u['sales'])
        svc.transition(second, 'editing', who)
        c, r = self.begin(who, task)
        out = r.json()
        self.s3.objects[out['fields']['key']] = b'\x00\x00\x00\x18ftypmp42' + b'0' * 50
        done = c.post(reverse('crm:studio_upload_finish', args=[second.pk]), {'token': out['token']})
        self.assertEqual(done.status_code, 403)
        self.assertEqual(second.versions.count(), 0)

    def test_a_client_adds_a_reference_video_directly(self):
        task = self.request('creative').tasks.get()
        c, r = self.begin(self.client_user, task, name='sample.mov', kind='reference')
        out = r.json()
        self.s3.objects[out['fields']['key']] = b'\x00\x00\x00\x14ftypqt  ' + b'0' * 50
        done = c.post(reverse('crm:studio_upload_finish', args=[task.pk]), {'token': out['token']})
        self.assertEqual(done.status_code, 200)
        v = task.versions.get()
        self.assertEqual((v.kind, v.media, v.client_visible, v.mime_type), ('reference', 'video', True, 'video/quicktime'))

    def test_playing_a_video_hands_the_browser_a_short_lived_link(self):
        task, who = self.working('video')
        c, r = self.begin(who, task)
        out = r.json()
        self.s3.objects[out['fields']['key']] = b'\x00\x00\x00\x18ftypmp42' + b'0' * 50
        c.post(reverse('crm:studio_upload_finish', args=[task.pk]), {'token': out['token']})
        v = task.versions.get()
        self.login('owner')
        resp = self.client.get(reverse('crm:studio_file', args=[v.pk]))
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp['Location'].startswith('https://signed.example.test/'))
        self.assertEqual(self.client.get(reverse('crm:studio_file', args=[v.pk]) + '?dl=1').status_code, 302)


class WithoutABucketTests(DeliveryBase):
    def test_with_no_bucket_the_browser_is_told_to_send_the_file_the_usual_way(self):
        task, who = self.working('video')
        r = self.web(who).post(reverse('crm:studio_upload_begin', args=[task.pk]), {'name': 'cut.mp4', 'size': 5000, 'kind': 'edit'})
        self.assertEqual((r.status_code, r.json()), (200, {'mode': 'server'}))


class CorsCommandTests(DeliveryBase):
    def test_the_command_prints_the_rule_and_changes_nothing(self):
        out = StringIO()
        call_command('crm_studio_cors', '--origin', 'https://crm.example.test/', stdout=out)
        text = out.getvalue()
        rule = json.loads(text[:text.index('\n\nNothing')])['CORSRules'][0]
        self.assertEqual(rule['AllowedOrigins'], ['https://crm.example.test'])
        self.assertIn('POST', rule['AllowedMethods'])
        self.assertIn('Nothing was changed', text)

    def test_it_asks_where_the_crm_is_opened_from_when_it_cannot_tell(self):
        from django.core.management.base import CommandError
        with self.settings(CSRF_TRUSTED_ORIGINS=[]):
            with self.assertRaises(CommandError):
                call_command('crm_studio_cors', stdout=StringIO())

    def test_apply_adds_the_rule_and_keeps_the_buckets_other_rules(self):
        client = mock.Mock()
        client.get_bucket_cors.return_value = {'CORSRules': [{'ID': 'other', 'AllowedOrigins': ['https://x'], 'AllowedMethods': ['GET']},
                                                            {'ID': 'btx-studio-direct-upload', 'AllowedOrigins': ['https://old'], 'AllowedMethods': ['POST']}]}
        fake = mock.Mock(client=client)
        with self.settings(CRM_IMAGE_BUCKET='bucket1'), mock.patch.object(storage, 'get_storage', return_value=fake):
            call_command('crm_studio_cors', '--origin', 'https://crm.example.test', '--apply', stdout=StringIO())
        rules = client.put_bucket_cors.call_args.kwargs['CORSConfiguration']['CORSRules']
        self.assertEqual([r['ID'] for r in rules], ['other', 'btx-studio-direct-upload'])
        self.assertEqual(rules[1]['AllowedOrigins'], ['https://crm.example.test'])        # the old copy of our rule was replaced, not duplicated
