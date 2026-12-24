"""Website -> CRM lead capture + notifications, and the CRM-managed Careers page."""
from __future__ import annotations

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from .base import CrmTestCase


def loaded(seconds_ago=30):
    """The signed page stamp of a contact page opened `seconds_ago`."""
    import time
    from django.core import signing
    return signing.dumps(int(time.time()) - seconds_ago, salt='pages.spam.stamp')


@override_settings(ALLOWED_HOSTS=['testserver'])
class WebsiteLeadTests(CrmTestCase):
    def test_contact_form_creates_lead_and_notifies(self):
        from crm.models import Lead, Notification
        r = self.client.post(reverse('pages:contact_submit'), {
            'name': 'Meera Joseph', 'email': 'meera@shop.test', 'company': 'Meera Sarees', 'project_type': 'online-store',
            'message': 'Need an online store.', 'budget': '', 'timeline': '', 'form_ts': loaded()})
        self.assertEqual(r.status_code, 200, r.content)
        lead = Lead.objects.get(email='meera@shop.test')
        self.assertEqual(lead.source.channel, 'website')
        self.assertIn('Need an online store', lead.notes)
        # the owner (or, with no owner, the triage users) were told
        self.assertTrue(Notification.objects.filter(event_type__in=['website_lead', 'lead_assigned', 'info'],
                                                    title__icontains='Meera').exists())

    def test_quote_request_creates_lead(self):
        from crm.models import Lead
        r = self.client.post(reverse('pages:quote_request'), {
            'name': 'Ravi', 'phone': '9847012345', 'business_name': 'Ravi Mart', 'business_type': 'grocery-fmcg',
            'package': 'online-store'})
        self.assertEqual(r.status_code, 200, r.content)
        lead = Lead.objects.get(name='Ravi')
        self.assertEqual(lead.company, 'Ravi Mart')

    def test_repeat_submission_attaches_instead_of_duplicating(self):
        from crm.models import Lead
        data = {'name': 'Meera Joseph', 'email': 'meera@shop.test', 'project_type': 'online-store', 'message': 'Hi',
                'form_ts': loaded()}
        self.client.post(reverse('pages:contact_submit'), data)
        self.client.post(reverse('pages:contact_submit'), data)
        self.assertEqual(Lead.objects.filter(email='meera@shop.test').count(), 1)

    def test_website_failure_never_breaks_form(self):
        from unittest import mock
        with mock.patch('crm.modules.leads.website.capture', side_effect=RuntimeError('boom')):
            r = self.client.post(reverse('pages:contact_submit'), {
                'name': 'X Y', 'email': 'x@y.test', 'project_type': 'other', 'message': 'm', 'form_ts': loaded()})
        self.assertEqual(r.status_code, 200)


@override_settings(ALLOWED_HOSTS=['testserver'])
class ContactSpamTests(CrmTestCase):
    """The contact form keeps bots and spam out of the leads list without bothering real visitors."""

    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()

    def post(self, **over):
        data = {'name': 'Meera Joseph', 'email': 'meera@shop.test', 'project_type': 'online-store',
                'message': 'We sell sarees and need an online store with payments.', 'form_ts': loaded()}
        data.update(over)
        return self.client.post(reverse('pages:contact_submit'), {k: v for k, v in data.items() if v is not None})

    def leads(self):
        from crm.models import Lead
        return Lead.objects.filter(source__channel='website').count()

    def test_the_page_carries_the_stamp_and_the_hidden_trap(self):
        html = self.client.get(reverse('pages:contact')).content.decode()
        self.assertIn('name="form_ts"', html)
        self.assertIn('name="website"', html)

    def test_bots_are_told_it_went_through_but_nothing_is_kept(self):
        from pages.models import ContactSubmission
        for over in ({'website': 'http://spam.test'}, {'form_ts': None}, {'form_ts': 'forged'},
                     {'form_ts': loaded(seconds_ago=0)}):
            r = self.post(**over)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()['success'])
        self.assertEqual(ContactSubmission.objects.count(), 0)
        self.assertEqual(self.leads(), 0)

    def test_a_page_left_open_for_days_asks_for_a_reload(self):
        r = self.post(form_ts=loaded(seconds_ago=3 * 24 * 3600))
        self.assertEqual(r.status_code, 400)
        self.assertIn('reload', r.json()['errors']['__all__'])

    def test_only_the_offered_choices_are_accepted(self):
        r = self.post(project_type='How can we partner with you?', budget='Select a range...')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.leads(), 0)

    def test_spam_text_is_kept_for_review_but_never_becomes_a_lead(self):
        from django.core import mail
        from pages.models import ContactSubmission
        for text in ('Read the news and earn $50,000,000 per month https://telegra.ph/x',
                     'Jfeuwgduwefhw fuhefyugewfhqwyfuewu uwqduiqwhfqefhwduhwfe uwhidwdfefue bthinkx.com',
                     'Hi, I just visited bthinkx.com and wondered about a video. Our prices start from just $195.',
                     'What happens if your website publishes one 2000-word SEO article every day?'):
            self.assertTrue(self.post(message=text).json()['success'])
        self.assertEqual(ContactSubmission.objects.exclude(spam_reason='').count(), 4)
        self.assertEqual(self.leads(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_a_real_enquiry_still_becomes_a_lead(self):
        from pages.models import ContactSubmission
        r = self.post(message='Our shop is at www.meerasarees.in, we want ads across Kerala. Budget is flexible.')
        self.assertTrue(r.json()['success'])
        self.assertEqual(ContactSubmission.objects.get().spam_reason, '')
        self.assertEqual(self.leads(), 1)

    def test_one_connection_can_send_five_an_hour(self):
        for i in range(5):
            self.assertEqual(self.post(email=f'p{i}@shop.test').status_code, 200)
        self.assertEqual(self.post(email='p6@shop.test').status_code, 429)

    def test_marking_a_lead_as_spam_closes_it_with_no_win_back(self):
        from crm.models import Lead
        from crm.modules.leads import services as svc
        self.post()
        lead = Lead.objects.get(email='meera@shop.test')
        Lead.objects.filter(pk=lead.pk).update(owner=self.u['sales'])
        lead.refresh_from_db()
        svc.mark_lost(lead, self.u['owner'], reason='spam', notes='Bot')
        lead.refresh_from_db()
        self.assertEqual((lead.stage, lead.lost_reason, lead.is_invalid, lead.win_back_date), ('lost', 'spam', True, None))


@override_settings(ALLOWED_HOSTS=['testserver'])
class CareersTests(CrmTestCase):
    def test_hr_posts_job_and_it_appears_on_website(self):
        from pages.models import JobPosting
        self.login('hr')
        r = self.client.post(reverse('crm:career_create'), {
            'title': 'Django Developer', 'department': 'Engineering', 'location': 'Remote', 'employment_type': 'full_time',
            'summary': 'Build things', 'description': 'Details', 'sort_order': 0, 'is_published': 'on'})
        self.assertEqual(r.status_code, 302, r.content.decode()[:500])
        job = JobPosting.objects.get(title='Django Developer')
        self.assertEqual(job.slug, 'django-developer')
        self.client.logout()
        self.assertContains(self.client.get(reverse('pages:careers')), 'Django Developer')
        self.login('hr')
        self.client.post(reverse('crm:career_toggle', args=[job.pk]))
        self.client.logout()
        self.assertNotContains(self.client.get(reverse('pages:careers')), 'Django Developer')

    def test_application_flow_and_pages_render(self):
        from pages.models import JobApplication, JobPosting
        job = JobPosting.objects.create(title='QA', slug='qa', summary='s', description='d', is_published=True)
        r = self.client.post(reverse('pages:career_apply'), {
            'job': job.pk, 'full_name': 'Anil K', 'email': 'anil@x.test', 'phone': '9847000000',
            'resume': SimpleUploadedFile('cv.pdf', b'%PDF-1.4 test', content_type='application/pdf')})
        self.assertEqual(r.status_code, 200, r.content)
        app = JobApplication.objects.get()
        self.login('hr')
        for name in ('crm:career_list', 'crm:career_applications', 'crm:career_create'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.assertContains(self.client.get(reverse('crm:career_applications')), 'Anil K')
        self.client.post(reverse('crm:career_application_update', args=[app.pk]), {'status': 'shortlisted'})
        app.refresh_from_db()
        self.assertEqual(app.status, 'shortlisted')
        self.assertEqual(self.client.get(reverse('crm:career_application_resume', args=[app.pk])).status_code, 200)

    def test_sales_user_cannot_open_careers(self):
        self.login('sales')
        self.assertIn(self.client.get(reverse('crm:career_list')).status_code, (302, 403, 404))
