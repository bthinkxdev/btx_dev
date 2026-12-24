"""BEE's chat: conversations are kept and carried on, replies are worked out in steps, and nothing is sent twice."""
from __future__ import annotations

import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from crm.core import llm, ratelimit
from crm.models import AuditLog, BeeChange, BeeChat, BeeFile, BeeMessage
from crm.modules.desk import chat as chat_views

from .bee import BeeTestCase, Script, call


class HistoryTests(BeeTestCase):
    def test_a_conversation_is_kept_and_carried_on(self):
        _, _, chat = self.say('Remember the Onam campaign', 'Noted, the Onam campaign.')
        reply, script, same = self.say('What did I just mention?', 'The Onam campaign.', chat=chat)
        self.assertEqual(same, chat)
        sent = script.seen[0]
        self.assertEqual([m['role'] for m in sent], ['system', 'user', 'assistant', 'user'])
        self.assertIn('Onam campaign', sent[1]['content'])
        r = self.client.get(reverse('crm:bee_chat', args=[chat])).json()
        self.assertEqual([m['role'] for m in r['messages']], ['user', 'bee', 'user', 'bee'])
        self.assertEqual(r['chat']['title'], 'Remember the Onam campaign')
        self.assertFalse(r['older'])

    def test_long_titles_are_cut_at_a_word(self):
        _, _, chat = self.say('Please show me every single lead that came from the website campaign last quarter', 'Sure.')
        title = BeeChat.objects.get(pk=chat).title
        self.assertLessEqual(len(title), 61)
        self.assertTrue(title.endswith('…'), title)

    def test_older_messages_come_in_pages(self):
        chat = BeeChat.objects.create(user=self.u['owner'], title='Long')
        BeeMessage.objects.bulk_create([BeeMessage(chat=chat, role='user', text=f'm{i}') for i in range(95)])
        url = reverse('crm:bee_chat', args=[chat.pk])
        page = self.client.get(url).json()
        self.assertEqual((page['messages'][0]['text'], page['messages'][-1]['text'], page['older']), ('m55', 'm94', True))
        page = self.client.get(f"{url}?before={page['messages'][0]['id']}").json()
        self.assertEqual((page['messages'][0]['text'], page['older']), ('m15', True))
        page = self.client.get(f"{url}?before={page['messages'][0]['id']}").json()
        self.assertEqual((len(page['messages']), page['older']), (15, False))

    def test_the_list_is_searchable_paged_and_pinned_first(self):
        old = timezone.now() - timedelta(days=3)
        for i in range(35):
            BeeChat.objects.create(user=self.u['owner'], title=f'Chat {i:02}', updated_at=old + timedelta(minutes=i))
        pinned = BeeChat.objects.get(title='Chat 00')
        self.post('bee_chat_edit', pinned.pk, 'pin', body={'pinned': True})
        BeeMessage.objects.create(chat=BeeChat.objects.get(title='Chat 05'), role='bee', text='The Kochi invoice is paid.')
        first = self.client.get(reverse('crm:bee_chats')).json()
        self.assertEqual([c['title'] for c in first['chats'][:2]], ['Chat 00', 'Chat 34'])
        self.assertTrue(first['more'])
        rest = self.client.get(reverse('crm:bee_chats') + '?offset=30').json()
        self.assertEqual((len(rest['chats']), rest['more']), (5, False))
        found = self.client.get(reverse('crm:bee_chats') + '?q=kochi').json()
        self.assertEqual([c['title'] for c in found['chats']], ['Chat 05'])

    def test_rename_and_delete(self):
        _, _, chat = self.say('hello', 'Hi.')
        self.assertEqual(self.post('bee_chat_edit', chat, 'rename', body={'title': '  Sales   plan  '}).json()['chat']['title'], 'Sales plan')
        self.assertEqual(self.post('bee_chat_edit', chat, 'rename', body={'title': ' '}).status_code, 400)
        self.assertEqual(self.post('bee_chat_edit', chat, 'delete').status_code, 200)
        self.assertFalse(BeeChat.objects.filter(pk=chat).exists())
        self.assertFalse(BeeMessage.objects.exists())
        self.assertTrue(AuditLog.objects.filter(action='desk.asked').exists())      # the audit trail stays

    def test_chats_are_private_to_their_owner(self):
        self.lead(self.u['sales'], 'Anita')
        change = self.propose('Add a note to lead Anita', f'/crm/leads/{self._lead_pk()}/', 'Add note', **{'add_note-summary': 'x'})
        chat = BeeChat.objects.get()
        reply = chat.messages.filter(role='bee').last()
        stored = BeeFile.objects.create(user=self.u['owner'], name='a.txt', size=1, data=b'a')
        other = get_user_model().objects.create_superuser('second', 'second@example.test', 'x')
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse('crm:bee_chats')).json()['chats'], [])
        self.assertEqual(self.client.get(reverse('crm:bee_chat', args=[chat.pk])).status_code, 404)
        for name, args in (('bee_chat_edit', (chat.pk, 'delete')), ('bee_step', (reply.pk,)), ('bee_stop', (reply.pk,)),
                           ('bee_retry', (reply.pk,)), ('bee_change', (change['id'], 'confirm'))):
            self.assertEqual(self.post(name, *args).status_code, 404, name)
        self.assertEqual(self.client.get(reverse('crm:bee_file', args=[stored.pk])).status_code, 404)
        self.assertEqual(self.post('bee_send', body={'text': 'hi', 'chat': chat.pk}).status_code, 404)
        self.assertEqual(BeeChange.objects.get().state, 'pending')

    def _lead_pk(self):
        from crm.models import Lead
        return Lead.objects.get().pk


class SendingTests(BeeTestCase):
    def test_the_same_message_sent_twice_is_stored_once(self):
        script = Script('Once.')
        with mock.patch.object(llm, 'converse', script):
            first = self.post('bee_send', body={'text': 'hello', 'nonce': 'abc-1'}).json()
            again = self.post('bee_send', body={'text': 'hello', 'nonce': 'abc-1'}).json()
            self.work(first['reply'])
        self.assertEqual(first['user']['id'], again['user']['id'])
        self.assertEqual((BeeChat.objects.count(), BeeMessage.objects.count()), (1, 2))

    def test_a_new_message_stops_an_unfinished_reply(self):
        with mock.patch.object(llm, 'converse', Script('late')):
            first = self.post('bee_send', body={'text': 'one'}).json()
            second = self.post('bee_send', body={'text': 'two', 'chat': first['chat']['id']}).json()
            old = self.post('bee_step', first['reply']['id']).json()['message']
            self.work(second['reply'])
        self.assertEqual(old['state'], 'stopped')

    def test_stopping_during_a_step_keeps_it_stopped(self):
        with mock.patch.object(llm, 'converse', Script()):
            first = self.post('bee_send', body={'text': 'delete nothing'}).json()
        reply = BeeMessage.objects.get(pk=first['reply']['id'])

        def answer_after_a_stop(messages):
            chat_views._stop(BeeMessage.objects.filter(pk=reply.pk))
            return 'I should be thrown away.'
        with mock.patch.object(llm, 'converse', Script(answer_after_a_stop)):
            data = self.post('bee_step', reply.pk).json()['message']
        self.assertEqual((data['state'], data['text']), ('stopped', 'Stopped. Nothing was changed.'))

    def test_only_one_request_works_on_a_reply(self):
        with mock.patch.object(llm, 'converse', Script('done')):
            first = self.post('bee_send', body={'text': 'hello'}).json()
            BeeMessage.objects.filter(pk=first['reply']['id']).update(claimed_until=timezone.now() + timedelta(seconds=30))
            waiting = self.post('bee_step', first['reply']['id']).json()
            self.assertEqual((waiting['message']['state'], waiting['wait'] > 0), ('working', True))
            BeeMessage.objects.filter(pk=first['reply']['id']).update(claimed_until=timezone.now() - timedelta(seconds=1))
            self.assertEqual(self.work(first['reply'])['text'], 'done')

    def test_progress_is_shown_between_steps(self):
        lead = self.lead(self.u['sales'], 'Meera')
        with mock.patch.object(llm, 'converse', Script(call('open_page', path=f'/crm/leads/{lead.pk}/'), 'Found.')):
            first = self.post('bee_send', body={'text': 'open Meera'}).json()
            middle = self.post('bee_step', first['reply']['id']).json()['message']
            self.assertEqual((middle['state'], middle['progress']), ('working', f'Reading {lead.code} {lead.name}'))
            self.assertEqual(self.work(middle)['text'], 'Found.')
        meta = BeeMessage.objects.get(pk=first['reply']['id']).meta
        self.assertEqual(meta['records'], [{'title': f'{lead.code} {lead.name}', 'path': f'/crm/leads/{lead.pk}/'}])

    def test_later_turns_know_which_records_were_meant(self):
        lead = self.lead(self.u['sales'], 'Meera')
        _, _, chat = self.say('open Meera', call('open_page', path=f'/crm/leads/{lead.pk}/'), 'Here is Meera.')
        _, script, _ = self.say('add a note to her', 'What should it say?', chat=chat)
        self.assertIn(f'/crm/leads/{lead.pk}/', json.dumps(script.seen[0]))

    def test_a_busy_ai_service_is_waited_for_without_holding_the_server(self):
        with mock.patch.object(llm, 'converse', Script(llm.LLMBusy(7, 'busy'), 'Back.')):
            first = self.post('bee_send', body={'text': 'hello'}).json()
            r = self.post('bee_step', first['reply']['id']).json()
            self.assertEqual((r['wait'], r['message']['state']), (7, 'working'))
            self.assertEqual(self.work(r['message'])['text'], 'Back.')

    def test_a_long_wait_switches_to_the_backup_model(self):
        reply, script, _ = self.say('hello', llm.LLMBusy(600, 'quota'), 'From the backup.')
        self.assertEqual(script.models, ['main-model', 'backup-model'])
        self.assertEqual((reply['text'], reply['engine']), ('From the backup.', 'backup-model'))

    def test_when_no_model_answers_a_question_still_gets_the_numbers(self):
        reply, _, _ = self.say('how are we doing?', llm.LLMUnavailable('x'), llm.LLMUnavailable('y'))
        self.assertEqual((reply['state'], reply['engine']), ('done', 'rules'))
        self.assertIn('Business today', reply['text'])

    def test_when_no_model_answers_a_job_is_not_pretended(self):
        reply, _, _ = self.say('Delete the lead Anita', llm.LLMUnavailable('x'), llm.LLMUnavailable('y'))
        self.assertEqual(reply['state'], 'failed')
        self.assertIn('Nothing was changed', reply['text'])
        again = self.post('bee_retry', reply['id']).json()['message']
        with mock.patch.object(llm, 'converse', Script('Now it works.')):
            self.assertEqual(self.work(again)['text'], 'Now it works.')
        self.assertFalse(BeeMessage.objects.filter(pk=reply['id']).exists())

    def test_a_task_that_goes_in_circles_is_ended(self):
        reply, _, _ = self.say('loop', *[call('open_page', path='/crm/leads/') for _ in range(12)])
        self.assertEqual(reply['state'], 'failed')

    def test_sending_is_rate_limited(self):
        with mock.patch.object(ratelimit, 'hit', return_value=False):
            self.assertEqual(self.post('bee_send', body={'text': 'hi'}).status_code, 429)
        self.assertFalse(BeeMessage.objects.exists())


class ModelCallTests(BeeTestCase):
    def reply(self, status, body='', headers=None, message=None):
        response = mock.Mock(status_code=status, text=body, headers=headers or {})
        response.json.return_value = {'choices': [{'message': message or {}}]}
        return mock.patch('crm.core.llm.requests.post', return_value=response)

    def ask(self):
        return llm.converse([{'role': 'user', 'content': 'hi'}], [], model='main-model')

    def test_the_providers_answers_are_told_apart(self):
        with self.reply(200, message={'content': 'Hello'}):
            self.assertEqual(self.ask()['content'], 'Hello')
        with self.reply(429, headers={'retry-after': '12'}), self.assertRaises(llm.LLMBusy) as busy:
            self.ask()
        self.assertEqual(busy.exception.wait, 12)
        for body in ('{"error":{"code":"tool_use_failed"}}', '{"error":{"message":"Tool call validation failed: ..."}}'):
            with self.reply(400, body), self.assertRaises(llm.LLMGarbled):
                self.ask()
        with self.reply(200, message={'content': ''}), self.assertRaises(llm.LLMGarbled):
            self.ask()
        with self.reply(500, 'oops'), self.assertRaises(llm.LLMUnavailable):
            self.ask()


class FileTests(BeeTestCase):
    def upload(self, name='bill.pdf', data=b'%PDF-1.4 test', kind='application/pdf'):
        return self.client.post(reverse('crm:bee_file_upload'), {'file': SimpleUploadedFile(name, data, content_type=kind)})

    def test_files_are_attached_to_the_message_and_named_to_the_model(self):
        stored = self.upload().json()['file']
        reply, script, chat = self.say('here is the bill', 'Got it.', files=[stored['id']])
        self.assertIn(f"A{stored['id']} bill.pdf", script.seen[0][-1]['content'])
        shown = self.client.get(reverse('crm:bee_chat', args=[chat])).json()['messages'][0]['files']
        self.assertEqual(shown, [{'id': stored['id'], 'name': 'bill.pdf', 'size': 13}])
        download = self.client.get(reverse('crm:bee_file', args=[stored['id']]))
        self.assertEqual((download.content, download['X-Content-Type-Options']), (b'%PDF-1.4 test', 'nosniff'))
        self.assertIn('attachment', download['Content-Disposition'])

    def test_files_that_are_empty_or_too_large_are_refused(self):
        self.assertEqual(self.upload(data=b'').status_code, 400)
        with mock.patch.object(chat_views, 'MAX_FILE_MB', 0):
            self.assertEqual(self.upload().status_code, 400)

    def test_deleting_a_chat_deletes_its_files(self):
        stored = self.upload().json()['file']
        _, _, chat = self.say('file', 'ok', files=[stored['id']])
        self.post('bee_chat_edit', chat, 'delete')
        self.assertFalse(BeeFile.objects.exists())
