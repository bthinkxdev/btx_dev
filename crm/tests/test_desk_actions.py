"""BEE doing things from the chat: real pages and forms, confirmation first, and the records she may never change."""
from __future__ import annotations

import inspect
import io
import json
import re
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from crm import urls as crm_urls
from crm.core import approvals, india
from crm.models import (Attachment, AuditLog, BeeChange, BeeFile, BusinessGoal, Client, Expense, ExpenseCategory, FollowUp,
                        Invoice, InvoiceLine, Lead, LeadActivity, Payment, Quotation, TimeEntry, UserSession, WorkTask)
from crm.modules.desk import agent, browse, changes, locks, pages

from .bee import BeeTestCase, call, form_ref


class LeadTests(BeeTestCase):
    def new_lead(self, chat=None, **extra):
        values = {'name': 'Anita Kumar', 'phone': '9847012345', 'services': ['Online Store'], 'priority': 'Hot',
                  'next_follow_up_at': self.tomorrow(), **extra}
        return self.propose('Add a new lead called Anita Kumar', '/crm/leads/new/', 'Save', chat=chat, **values)

    def test_nothing_is_saved_until_the_person_confirms(self):
        change = self.new_lead()
        self.assertEqual(change['state'], 'pending')
        self.assertIn('Name: Anita Kumar', BeeChange.objects.get().lines)
        self.assertFalse(Lead.objects.filter(name='Anita Kumar').exists())
        result = self.done(change)
        lead = Lead.objects.get(name='Anita Kumar')
        self.assertEqual((lead.priority, list(lead.services.all())), ('hot', [self.service]))
        self.assertEqual(result['message']['url'], reverse('crm:lead_detail', args=[lead.pk]))
        self.assertTrue(AuditLog.objects.filter(channel='bee', action='desk.acted').exists())

    def test_confirming_twice_saves_once(self):
        change = self.new_lead()
        self.done(change)
        again = self.decide(change)
        self.assertIn('already handled', again['message']['text'])
        self.assertEqual(Lead.objects.filter(name='Anita Kumar').count(), 1)

    def test_saying_yes_straight_after_confirms(self):
        self.new_lead()
        chat = BeeChange.objects.get().message.chat_id
        reply, _, _ = self.say('yes', chat=chat)
        self.assertTrue(reply['text'].startswith('Done.'), reply['text'])
        self.assertTrue(Lead.objects.filter(name='Anita Kumar').exists())

    def test_yes_never_reaches_back_to_an_older_change(self):
        self.new_lead()
        chat = BeeChange.objects.get().message.chat_id
        self.say('what happened today?', 'A quiet day.', chat=chat)
        reply, _, _ = self.say('yes', 'Yes to what?', chat=chat)
        self.assertEqual(reply['text'], 'Yes to what?')
        self.assertFalse(Lead.objects.filter(name='Anita Kumar').exists())
        self.assertEqual(BeeChange.objects.get().state, 'pending')           # still there to press

    def test_saying_no_drops_it(self):
        self.new_lead()
        chat = BeeChange.objects.get().message.chat_id
        reply, _, _ = self.say('no', chat=chat)
        self.assertIn('Nothing was changed', reply['text'])
        self.assertEqual(BeeChange.objects.get().state, 'cancelled')
        self.assertFalse(Lead.objects.filter(name='Anita Kumar').exists())

    def test_a_newer_change_replaces_the_older_one(self):
        first = self.new_lead()
        second = self.new_lead(name='Bina Thomas', phone='9847012399', chat=BeeChange.objects.get().message.chat_id)
        self.assertEqual(BeeChange.objects.get(pk=first['id']).state, 'replaced')
        self.assertIn('already handled', self.decide(first)['message']['text'])
        self.done(second)
        self.assertEqual(list(Lead.objects.values_list('name', flat=True)), ['Bina Thomas'])

    def test_a_change_expires(self):
        change = self.new_lead()
        BeeChange.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIn('expired', self.decide(change)['message']['text'])
        self.assertFalse(Lead.objects.filter(name='Anita Kumar').exists())

    def test_the_crms_own_validation_still_applies(self):
        result = self.decide(self.new_lead(phone='', email=''))
        self.assertEqual(result['change']['state'], 'failed')
        self.assertIn('phone number or an email', result['message']['text'])
        self.assertFalse(Lead.objects.filter(name='Anita Kumar').exists())

    def test_missing_required_values_go_back_to_the_model(self):
        reply, script, _ = self.say('Add a lead called Anita', *self.submit('/crm/leads/new/', 'Save', name='Anita'),
                                    'Which service are they interested in?')
        self.assertFalse(reply['changes'])
        self.assertIn('Still needed', script.seen[-1][-1]['content'])

    def test_editing_changes_only_what_was_asked(self):
        lead = self.lead(self.u['sales'], 'Ravi', city='Kochi', company='Ravi Traders')
        lead.services.add(self.service)
        change = self.propose('Change the city of lead Ravi to Thrissur', f'/crm/leads/{lead.pk}/edit/', 'Save', city='Thrissur')
        self.assertEqual(change['lines'], ['City: Thrissur (was Kochi)'])
        self.assertIn(lead.name, change['record'])
        before = (lead.name, lead.phone, lead.company, lead.value, lead.source_id, lead.owner_id)
        self.done(change)
        lead.refresh_from_db()
        self.assertEqual(lead.city, 'Thrissur')
        self.assertEqual((lead.name, lead.phone, lead.company, lead.value, lead.source_id, lead.owner_id), before)
        self.assertEqual(list(lead.services.all()), [self.service])

    def test_deleting_a_lead_archives_it_and_voice_needs_the_word_confirm(self):
        lead = self.lead(self.u['sales'], 'Old')
        change = self.propose('Delete the lead Old', f'/crm/leads/{lead.pk}/', 'Archive', reason='Duplicate entry from last week')
        self.assertTrue(change['danger'])
        chat = BeeChange.objects.get().message.chat_id
        reply, _, _ = self.say('yeah', chat=chat, via='voice')
        self.assertIn('confirm', reply['text'])
        lead.refresh_from_db()
        self.assertIsNone(lead.archived_at)
        reply, _, _ = self.say('yes, confirm', chat=chat, via='voice')
        self.assertTrue(reply['text'].startswith('Done.'), reply['text'])
        lead.refresh_from_db()
        self.assertIsNotNone(lead.archived_at)

    def test_notes_and_follow_ups(self):
        lead = self.lead(self.u['sales'], 'Meera')
        follow = FollowUp.objects.create(lead=lead, kind='call', due_at=timezone.now() + timedelta(hours=2), assignee=self.u['sales'])
        self.done(self.propose('Add a note to lead Meera', f'/crm/leads/{lead.pk}/', 'Add note', **{'add_note-summary': 'Wants a demo'}))
        self.assertTrue(lead.activities.filter(kind='note', summary='Wants a demo').exists())
        # the screen fills in which follow-up with script: BEE is told, and fills it in
        reply, script, _ = self.say('Complete the follow-up for Meera', call('open_page', path=f'/crm/leads/{lead.pk}/'),
                                    lambda m: call('submit_form', page=f'/crm/leads/{lead.pk}/', form=form_ref(m, 'Complete follow-up'),
                                                   values={'complete-follow_up': follow.pk, 'complete-outcome': 'Agreed to a demo',
                                                           'complete-next_due': self.tomorrow()}))
        self.assertIn(f'complete-follow_up={follow.pk}', script.seen[1][-1]['content'])
        self.done(reply['changes'][0])
        follow.refresh_from_db()
        self.assertEqual(follow.status, 'done')

    def test_follow_ups_can_be_completed_from_the_calendar(self):
        lead = self.lead(self.u['sales'], 'Cal')
        follow = FollowUp.objects.create(lead=lead, kind='call', due_at=timezone.now() + timedelta(hours=1), assignee=self.u['sales'])
        change = self.propose('Mark the call with Cal done', '/crm/follow-ups/?view=week', 'Done', **{
            'complete-outcome': 'Spoke, all good', 'complete-next_due': self.tomorrow()})
        self.done(change)
        follow.refresh_from_db()
        self.assertEqual(follow.status, 'done')

    def test_searching_reads_the_real_list(self):
        lead = self.lead(self.u['sales'], 'Findme')
        reply, script, _ = self.say('Show me the lead Findme', call('open_page', path='/crm/leads/?q=Findme'), 'I found them.')
        shown = script.seen[-1][-1]['content']
        self.assertIn('Findme', shown)
        self.assertIn(f'/crm/leads/{lead.pk}/', shown)
        self.assertEqual(reply['text'], 'I found them.')


class OtherRecordTests(BeeTestCase):
    def test_a_client_can_be_edited(self):
        change = self.propose('Update the Acme website', f'/crm/clients/{self.client_obj.pk}/edit/', 'Save', website='https://acme.example')
        self.done(change)
        self.assertEqual(Client.objects.get(pk=self.client_obj.pk).website, 'https://acme.example')

    def test_a_quotation_with_several_lines(self):
        change = self.propose('Quote Acme for two items', f'/crm/quotations/new/?client={self.client_obj.pk}', 'Save draft', **{
            'lines-0-service': 'Online Store', 'lines-0-description': 'Store', 'lines-0-quantity': 1, 'lines-0-unit_price': 20000,
            'lines-1-description': 'Training', 'lines-1-quantity': 2, 'lines-1-unit_price': 1500, 'lines-1-sac_code': '998314'})
        self.assertIn('Line 2, unit price: 1500', change['lines'])
        self.done(change)
        q = Quotation.objects.latest('pk')
        self.assertEqual([(l.description, l.quantity, l.unit_price) for l in q.lines.order_by('sort', 'pk')],
                         [('Store', Decimal('1'), Decimal('20000')), ('Training', Decimal('2'), Decimal('1500'))])

    def test_choosing_a_service_fills_its_line_like_the_screen_does(self):
        change = self.propose('Quote Acme one online store at 20000', f'/crm/quotations/new/?client={self.client_obj.pk}', 'Save draft',
                              **{'lines-0-service': 'Online Store', 'lines-0-unit_price': 20000})
        self.assertIn('Line 1, description: Online Store (from the service)', change['lines'])
        self.done(change)
        line = Quotation.objects.latest('pk').lines.get()
        self.assertEqual((line.description, line.sac_code, line.unit_price, line.tax_rate),
                         ('Online Store', '998314', Decimal('20000'), self.service.tax_for(india.today())[1]))
        change = self.propose('Invoice Acme one online store', f'/crm/invoices/new/?client={self.client_obj.pk}', 'Save draft',
                              **{'lines-0-service': 'Online Store'})
        self.done(change)
        line = Invoice.objects.latest('pk').lines.get()
        self.assertEqual((line.description, line.unit_price), ('Online Store', Decimal('10000')))

    def test_new_invoices_can_be_created_and_old_ones_stay_as_they_were(self):
        old = self.make_invoice()
        before = Invoice.objects.filter(pk=old.pk).values().get()
        change = self.propose('Invoice Acme for hosting', f'/crm/invoices/new/?client={self.client_obj.pk}', 'Save draft', **{
            'lines-0-description': 'Hosting', 'lines-0-quantity': 1, 'lines-0-unit_price': 5000, 'lines-0-sac_code': '998315'})
        self.done(change)
        new = Invoice.objects.latest('pk')
        self.assertNotEqual(new.pk, old.pk)
        self.assertEqual(new.lines.get().description, 'Hosting')
        self.assertEqual(Invoice.objects.filter(pk=old.pk).values().get(), before)

    def test_a_payment_can_be_recorded_with_its_proof(self):
        inv = self.make_invoice()
        proof = self.client.post(reverse('crm:bee_file_upload'), {'file': SimpleUploadedFile(
            'proof.pdf', b'%PDF-1.4 proof', content_type='application/pdf')}).json()['file']
        change = self.propose('Record 5000 received from Acme by UPI', f'/crm/payments/record/?invoice={inv.pk}', 'Record payment',
                              amount=5000, method='UPI', reference_number='UTR-77', proof=f"A{proof['id']}")
        self.assertIn('Proof or receipt'.split()[0], ' '.join(change['lines']))
        before = Invoice.objects.filter(pk=inv.pk).values().get()
        self.done(change)
        payment = Payment.objects.get(reference_number='UTR-77')
        self.assertEqual((payment.amount, payment.status), (Decimal('5000'), 'verified'))   # the owner's own entry
        after = Invoice.objects.filter(pk=inv.pk).values().get()
        moved = {k for k in after if after[k] != before[k]} - {'updated_at', 'row_version', 'updated_by_id'}
        self.assertEqual(moved, {'paid_amount', 'balance', 'status'}, 'only what a payment settles')
        self.assertEqual((after['status'], after['balance'], after['grand_total']),
                         ('partially_paid', Decimal('6800.00'), before['grand_total']))

    def test_an_expense_can_be_added(self):
        category = ExpenseCategory.objects.get(name='Office and miscellaneous')
        change = self.propose('Add an expense of 900 for paper', '/crm/expenses/new/', 'Save draft', category=category.name,
                              description='Printer paper', bill_date=india.today().isoformat(), amount_before_tax=900)
        self.done(change)
        self.assertEqual(Expense.objects.get().description, 'Printer paper')

    def test_a_file_can_be_put_on_a_record(self):
        stored = BeeFile.objects.create(user=self.u['owner'], name='logo.pdf', content_type='application/pdf', size=12,
                                        data=b'%PDF-1.4 abc')
        change = self.propose('Attach the logo to Acme', f'/crm/leads/{self.lead(self.u["sales"], "Doc").pk}/', 'Upload',
                              file=f'A{stored.pk}')
        self.done(change)
        self.assertEqual(Attachment.objects.get().original_name, 'logo.pdf')

    def test_goals_can_be_set_and_removed(self):
        self.done(self.propose('Set a goal of 40 leads', '/crm/business-staff/goals/', 'Save', metric='New leads', target=40))
        goal = BusinessGoal.objects.get()
        change = self.propose('Remove the leads goal', '/crm/business-staff/goals/', 'Remove')
        self.assertTrue(change['danger'])
        self.done(change)
        self.assertFalse(BusinessGoal.objects.filter(pk=goal.pk).exists())

    @override_settings(CRM_PRIVATE_MEDIA_ROOT=tempfile.mkdtemp(prefix='bee-studio-'), CRM_IMAGE_BUCKET='')
    def test_client_photos_can_be_sent_to_the_studio(self):
        picture = io.BytesIO()
        Image.new('RGB', (900, 900), 'orange').save(picture, 'PNG')
        stored = BeeFile.objects.create(user=self.u['owner'], name='mug.png', content_type='image/png',
                                        size=len(picture.getvalue()), data=picture.getvalue())
        change = self.propose('Send this photo to the studio for Acme', '/crm/studio/new/', 'Create task', title='Mug photo',
                              assignee='Decide later', client='Acme', category='Photo editing',
                              description='Please remove the background', reference_photos=f'A{stored.pk}')
        self.done(change)
        task = WorkTask.objects.get()
        self.assertEqual((task.client, task.category, task.requirement.note), (self.client_obj, 'photo_edit', 'Please remove the background'))
        self.assertEqual(task.versions.get().kind, 'reference')
        self.assertIsNotNone(task.requirement.submitted_at)

    def test_a_new_user_gets_a_password_only_the_person_sees(self):
        change = self.propose('Add a user Nisha', '/crm/settings/users/', 'Add user', **{
            'new-first_name': 'Nisha', 'new-username': 'nisha', 'new-email': 'nisha@example.test', 'new-roles': ['Sales Executive']})
        self.assertTrue(change['danger'])
        result = self.done(change)
        url = result['message']['url']
        password = self.client.session['crm_temp_password']['password']
        _, script, _ = self.say('show Nisha', call('open_page', path=url), 'Here is Nisha.')
        self.assertNotIn(password, json.dumps(script.seen))
        self.assertContains(self.client.get(url), password)                    # still there for the person


class LockTests(BeeTestCase):
    def refused(self, path, title):
        reply, script, _ = self.say('change it', *self.submit(path, title), 'I cannot change that.')
        self.assertFalse(reply['changes'], reply)
        return script.seen[-1][-1]['content']

    def test_existing_invoices_cannot_be_edited_or_issued(self):
        inv = self.make_invoice(issue=False)
        for path, title in ((f'/crm/invoices/{inv.pk}/edit/', 'Save'), (f'/crm/invoices/{inv.pk}/', 'Issue')):
            self.assertIn('Existing invoices are locked', self.refused(path, title))

    def test_payment_records_and_expenses_cannot_be_changed(self):
        pay = self.pay('500')
        pay.status = 'pending_verification'
        pay.submitted_by = self.u['finance']
        pay.save()
        self.assertIn('Payment records are locked', self.refused(f'/crm/payments/{pay.pk}/', 'Verify'))
        category = ExpenseCategory.objects.get(name='Office and miscellaneous')
        expense = Expense.objects.create(kind='expense', category=category, description='Tea', bill_date=india.today(),
                                         amount_before_tax=Decimal('100'), total=Decimal('100'), payable_amount=Decimal('100'),
                                         created_by=self.u['finance'])
        self.assertIn('Expenses are locked', self.refused(f'/crm/expenses/{expense.pk}/edit/', 'Save'))

    def test_a_side_door_into_a_locked_record_is_rolled_back(self):
        """Approving through the approvals page would change the expense, which that page's address does not reveal."""
        from crm.modules.expenses import services as es
        category = ExpenseCategory.objects.get(name='Office and miscellaneous')
        expense = Expense(kind='expense', category=category, description='Chair', bill_date=india.today(),
                          amount_before_tax=Decimal('900'), created_by=self.u['finance'])
        es.recompute(expense)
        expense.save()
        es.submit(expense, self.u['finance'])
        expense.refresh_from_db()
        req = approvals.pending_for(expense)
        reply, script, _ = self.say('Approve the chair', *self.submit(f'/crm/approvals/{req.pk}/', 'Approve'), 'Which button?')
        self.assertIn('Say which button', script.seen[-1][-1]['content'])            # approve or reject is never guessed
        change = self.propose('Approve the chair', f'/crm/approvals/{req.pk}/', 'Approve', button='Approve')
        before = Expense.objects.filter(pk=expense.pk).values().get()
        result = self.decide(change)
        self.assertEqual(result['change']['state'], 'failed', result['message']['text'])
        self.assertIn('existing expense', result['message']['text'])
        self.assertEqual(Expense.objects.filter(pk=expense.pk).values().get(), before)
        req.refresh_from_db()
        self.assertEqual(req.status, 'pending')

    def locked(self, change):
        with self.assertRaises(locks.Locked):
            with transaction.atomic(), locks.locked_records():             # how every change of hers is wrapped
                change()

    def test_money_records_are_locked_in_the_database(self):
        inv = self.make_invoice()
        pay = self.pay('100')
        snapshot = lambda: (list(Invoice.objects.values()), list(InvoiceLine.objects.values()), list(Payment.objects.values()))
        before = snapshot()
        line = inv.lines.get()
        for change in (lambda: Invoice.objects.filter(pk=inv.pk).update(grand_total=1), lambda: inv.lines.all().delete(),
                       lambda: Invoice.objects.filter(pk=inv.pk).update(status='cancelled'),
                       lambda: Invoice.objects.filter(pk=inv.pk).update(notes='changed'),
                       lambda: Invoice.objects.filter(pk=inv.pk).delete() if not inv.lines.exists() else inv.lines.get().delete(),
                       lambda: inv.lines.update(description='changed'), lambda: Payment.objects.filter(pk=pay.pk).delete(),
                       lambda: Payment.objects.filter(pk=pay.pk).update(amount=1),
                       lambda: InvoiceLine.objects.create(invoice=inv, description='extra', quantity=1, unit_price=1, tax_rate=0,
                                                          sac_code=line.sac_code)):
            self.locked(change)
        self.assertEqual(snapshot(), before)

    def test_history_cannot_be_rewritten_but_can_grow(self):
        lead, other = self.lead(self.u['sales']), self.lead(self.u['sales'])
        note = LeadActivity.objects.create(lead=lead, kind='note', summary='Original', actor=self.u['sales'])
        self.locked(lambda: LeadActivity.objects.filter(pk=note.pk).update(summary='Rewritten'))
        self.locked(lambda: LeadActivity.objects.filter(pk=note.pk).delete())
        session = UserSession.objects.create(user=self.u['sales'], session_key='s1', ended_at=timezone.now())
        self.locked(lambda: UserSession.objects.filter(pk=session.pk).update(ended_at=timezone.now() + timedelta(hours=1)))
        with transaction.atomic(), locks.locked_records():
            LeadActivity.objects.create(lead=lead, kind='note', summary='New one', actor=self.u['sales'])
            LeadActivity.objects.filter(pk=note.pk).update(lead=other)          # a merge moves history
            fresh = LeadActivity.objects.create(lead=lead, kind='note', summary='Draft', actor=self.u['sales'])
            LeadActivity.objects.filter(pk=fresh.pk).update(summary='Final')   # her own new entry
        note.refresh_from_db()
        self.assertEqual((note.summary, note.lead_id), ('Original', other.pk))

    def test_timesheet_entries_can_be_approved_but_not_altered(self):
        from crm.modules.projects import services as ps
        project = ps.create_project(self.u['pm'], client=self.client_obj, name='Site', manager=self.u['pm'],
                                    start_date=india.today(), due_date=india.today() + timedelta(days=10))
        entry = TimeEntry.objects.create(user=self.u['dev'], project=project, entry_date=india.today(), hours=Decimal('3'),
                                         status='submitted')
        self.locked(lambda: TimeEntry.objects.filter(pk=entry.pk).update(hours=Decimal('8')))
        self.locked(lambda: TimeEntry.objects.get(pk=entry.pk).delete())
        with transaction.atomic(), locks.locked_records():
            TimeEntry.objects.filter(pk=entry.pk).update(status='approved')


class SafetyTests(BeeTestCase):
    def test_closed_areas(self):
        for path in ('/crm/me/', 'https://example.com/crm/leads/', '/crm/leads/../me/', '/crm/leads/?export=csv',
                     '/crm/business-staff/send/', '/crm/mcp/authorize/1/', '/crm/pay/abc/', '/crm/q/abc/', '/crm/logout/',
                     '/crm/time/break/start/', '/crm/hr/employees/1/do/reveal/', '/crm/files/download/abc/'):
            with self.subTest(path=path), self.assertRaises(browse.Refused):
                browse.check_path(path)
        self.assertEqual(browse.check_path('leads/new'), '/crm/leads/new/')
        self.assertEqual(browse.check_path('/crm/settings/users/'), '/crm/settings/users/')

    def test_secrets_are_not_shown(self):
        text = browse.redact('PAN ABCDE1234F, GSTIN 32ABCDE1234F1Z5, Account number: 123456789012, IFSC HDFC0000001')
        for secret in ('ABCDE1234F,', '123456789012', 'HDFC0000001'):
            self.assertNotIn(secret, text)
        self.assertIn('32ABCDE1234F1Z5', text)

    def test_others_cannot_use_it(self):
        for who in ('manager', 'sales', 'auditor'):
            self.login(who)
            self.assertEqual(self.post('bee_send', body={'text': 'Delete the lead Anita'}).status_code, 403, who)

    def test_the_headers_own_buttons_are_not_offered(self):
        request = self.client.get(reverse('crm:dashboard_owner') + '?tab=ai').wsgi_request
        for path in ('/crm/leads/new/', '/crm/clients/'):
            actions = [f.action for f in browse.load(request, path)[1].forms]
            self.assertFalse([a for a in actions if '/logout/' in a or '/time/' in a], actions)

    def test_every_listed_page_opens(self):
        paths = [p for p in re.findall(r'(?<![\w=?])/crm/[a-z0-9\-/]+/(?![a-zA-Z0-9?])', agent.SITE_MAP) if '/ID/' not in p]
        self.assertGreater(len(paths), 60)
        request = self.client.get(reverse('crm:dashboard_owner') + '?tab=ai').wsgi_request
        for path in dict.fromkeys(paths):
            with self.subTest(path=path):
                opened, page = browse.load(request, path)
                self.assertTrue(browse.describe(opened, page))


class ReaderTests(BeeTestCase):
    def test_the_reader_keeps_what_a_browser_would_send(self):
        page = pages.read('''<main><h1>Edit</h1><form method="post" action="/crm/x/1/"><input type="hidden" name="v" value="3">
            <label for="a">Name *</label><input id="a" name="name" value="Ann">
            <select name="s"><option value="">-</option><option value="2" selected>Two</option></select>
            <label><input type="checkbox" name="t" value="9" checked> Web</label><textarea name="n">
hi</textarea><button>Save</button></form></main>''', '/crm/x/1/')
        form = page.forms[0]
        self.assertEqual(changes.build_data(form, {}, ['', '', 'Save']), {'v': '3', 'name': 'Ann', 's': ['2'], 't': ['9'], 'n': 'hi'})
        self.assertEqual((form.title, form.fields['name'].label, form.fields['name'].required, form.fields['t'].options),
                         ('Save', 'Name', True, [['9', 'Web']]))

    def test_pop_ups_filled_in_by_script(self):
        page = pages.read('''<main><button type="button" @click="dlOpen($store, 'dl_deliver', '/crm/deliverables/4/do/deliver/', {qty: 3, max: 3})">Mark delivered</button>
            <button type="button" @click="dlOpen($store, 'dl_deliver', '/crm/deliverables/5/do/deliver/', {})">Deliver five</button>
            <div data-modal="dl_deliver"><form method="post" id="form-dl_deliver" action=""><input name="note" required><button>Go</button></form></div>
            <div x-data><button type="button" @click="rv = 'hold'; show()">Put on hold</button>
            <button type="button" @click="rv = 'cancel'; show()">Cancel task</button>
            <form method="post" :action="'/crm/studio/7/do/' + rv + '/'"><textarea name="reason"></textarea><button>Confirm</button></form></div>
            <input type="checkbox" name="ids" value="8" form="bulk" aria-label="Select Anu">
            <form method="post" id="bulk" action="/crm/leads/bulk/"><button>Apply</button></form></main>''', '/crm/deliverables/')
        self.assertEqual([(f.title, f.action) for f in page.forms], [
            ('Apply', '/crm/leads/bulk/'), ('Mark delivered', '/crm/deliverables/4/do/deliver/'),
            ('Deliver five', '/crm/deliverables/5/do/deliver/'), ('Put on hold', '/crm/studio/7/do/hold/'),
            ('Cancel task', '/crm/studio/7/do/cancel/')])
        self.assertEqual(page.forms[0].fields['ids'].options, [['8', 'Select Anu']])


class CoverageTests(BeeTestCase):
    """Everything a person can do on screen must be doable in the chat, or be on this list with a reason."""
    SCREEN_ONLY = {
        'lead_delete': 'there is no delete button: leads are archived',
        'contact_edit': 'no screen edits a contact',
        'report_event': 'the screen reporting that a pop-up was seen',
        'push_subscribe': 'this device', 'push_unsubscribe': 'this device',
        'quotation_preview_totals': 'live preview', 'invoice_preview_totals': 'live preview', 'link_tax_preview': 'live preview',
        'studio_upload_begin': 'large-file route of a normal upload form', 'studio_upload_finish': 'large-file route', 'studio_task_file': 'a file attached from the task form',
        'studio_upload_file': "one photo on the client's own upload page", 'studio_upload_send': "sending from the client's own upload page",
        'studio_upload_voice': 'a voice recording', 'studio_voice_post': 'a voice recording',
        'lead_move': 'drag and drop; the lead page has Change stage',
        'dashboard_configure': 'dragging dashboard cards',
        'login': 'sign-in', 'two_factor': 'sign-in', 'logout': 'sign-in', 'mcp_authorize': 'connecting an app', 'profile': 'password',
        'break_start': 'the person\'s own break', 'break_end': 'the person\'s own break', 'work_notice_ack': 'the person\'s own notice',
        'pay_page': 'public', 'pay_return': 'public', 'pay_sandbox': 'public', 'public_quotation': 'public',
        'gateway_webhook': 'public', 'inbound_lead': 'public', 'meta_webhook': 'public', 'telephony_event': 'public',
        'ai_analyst_ask': 'BEE answers these herself',
        'bee_send': 'this chat', 'bee_step': 'this chat', 'bee_stop': 'this chat', 'bee_retry': 'this chat',
        'close_day_submit': "the person's end of day", 'closeday_evidence_upload': "screenshots from the person's phone",
        'attendance_notice': "the person's own advance notice", 'fines': 'HR waives a fine, with a reason, on screen',
        'closeday_evidence_review': 'a manager looks at the screenshot', 'closeday_override': 'a manager closes a day with a reason',
        'contact_intent': 'the Call and WhatsApp buttons',
        'bee_change': 'this chat', 'bee_chat_edit': 'this chat', 'bee_file_upload': 'this chat',
    }

    SELF_POSTING = {           # pages whose own form posts back to them, drawn by a shared helper
        'quotation_create': 'crm/quotations/builder.html', 'invoice_create': 'crm/billing/builder.html',
        'contract_create': 'crm/contracts/form.html',
    }

    def test_every_action_in_the_system_is_reachable_or_deliberately_not(self):
        templates = {p: p.read_text(encoding='utf-8') for p in Path(settings.BASE_DIR, 'crm', 'templates').rglob('*.html')}
        forms = '\n'.join(re.findall(r'<form[^\n]*|dlOpen\(\$store[^\n]*|formaction="[^"]*"|\.action=[^\n]*|:action="[^"]*"',
                                     '\n'.join(templates.values())))
        missing = []
        for pattern in crm_urls.urlpatterns:
            view, name = pattern.callback, pattern.name
            fn = inspect.unwrap(view)
            source = inspect.getsource(fn)
            module = inspect.getsource(inspect.getmodule(fn)).replace('\r\n', '\n')
            posts = (hasattr(view, 'view_class') and hasattr(view.view_class, 'post')) or any(
                mark in source for mark in ('request.POST', "method == 'POST'", 'json_body')) or bool(
                re.search(rf'@require_POST\n(?:@\w[^\n]*\n)*def {fn.__name__}\(', module))
            if not posts or name in self.SCREEN_ONLY:
                continue
            address = '/crm/' + re.sub(r'<(?:int:)?\w+>', '1', re.sub(r'<(?:slug|str|uuid|path):\w+>', 'x', str(pattern.pattern)))
            if any(re.match(rx, address) for rx, _ in changes.LOCKED_PAGES) or any(re.match(rx, address) for rx, _ in browse.CLOSED):
                continue                                            # locked or closed on purpose
            if re.search(rf"crm:{name}['\"]", forms) or name == 'studio_action':      # also built by script
                continue
            if name in self.SELF_POSTING:
                self.assertRegex(templates[Path(settings.BASE_DIR, 'crm', 'templates', self.SELF_POSTING[name])], r'method="post"')
                continue
            # a page that posts to itself: the template it draws holds a form without an address
            drawn = re.findall(r"'(crm/[\w/]+\.html)'", source) + re.findall(r"template_name = '(crm/[\w/]+\.html)'", source)
            if any(re.search(r'<form[^>]*method="post"', text) for path, text in templates.items()
                   if any(path.as_posix().endswith(d) for d in drawn)):
                continue
            missing.append(f'{name}  ({pattern.pattern})')
        self.assertEqual(missing, [], 'Give BEE a way to do these, or add them to SCREEN_ONLY with the reason:\n' + '\n'.join(missing))
