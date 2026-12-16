"""Shared helpers for tests that talk to BEE: a scripted stand-in for the AI model and the chat's own endpoints."""
from __future__ import annotations

import json
import re
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from crm.core import llm

from .test_desk import DeskBase


def call(name, **args):
    return {'content': '', 'tool_calls': [{'id': f'call-{name}', 'type': 'function',
                                           'function': {'name': name, 'arguments': json.dumps(args)}}]}


def form_ref(messages, title):
    """The F-number the model would read off the last page for the form with this title."""
    shown = [m for m in messages if m['role'] == 'tool'][-1]['content']
    found = re.search(rf'^(F\d+) "[^"]*{title}[^"]*"', shown, re.M | re.I)
    assert found, f'no form {title!r} in:\n{shown}'
    return found.group(1)


class Script:
    """Stands in for the AI model: plays the given turns and remembers what it was shown. A turn may be words (the
    reply), a tool call, a function of the messages, or an exception to raise. Out of turns, it repeats the last tool
    result, so a refusal shows up in the reply."""

    def __init__(self, *turns):
        self.turns, self.seen, self.models = list(turns), [], []

    def __call__(self, messages, tools, *, model='', **kw):
        self.seen.append(json.loads(json.dumps(messages)))
        self.models.append(model)
        turn = self.turns.pop(0) if self.turns else str(messages[-1]['content'])
        if callable(turn):
            turn = turn(messages)
        if isinstance(turn, Exception):
            raise turn
        return {'role': 'assistant', 'content': turn} if isinstance(turn, str) else turn


@override_settings(CHATBOT_API_KEY='k', CHATBOT_MODEL='main-model', CHATBOT_FALLBACK_MODEL='backup-model')
class BeeTestCase(DeskBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.login('owner')
        quiet = mock.patch.object(llm, 'complete', side_effect=llm.LLMUnavailable('test'))      # never call out
        quiet.start()
        self.addCleanup(quiet.stop)

    def post(self, name, *args, body=None):
        return self.client.post(reverse(f'crm:{name}', args=args), json.dumps(body or {}), content_type='application/json')

    def work(self, reply):
        """Run the steps of a reply until it is finished (as the page does)."""
        for _ in range(25):
            if reply['state'] != 'working':
                return reply
            reply = self.post('bee_step', reply['id']).json()['message']
        self.fail('the reply never finished')

    def say(self, text, *turns, **body):
        """Say something; returns (BEE's finished reply, the script, the chat id)."""
        script = Script(*turns)
        with mock.patch.object(llm, 'converse', script):
            r = self.post('bee_send', body={'text': text, **body})
            self.assertEqual(r.status_code, 200, r.content)
            data = r.json()
            reply = self.work(data['reply'])
        return reply, script, data['chat']['id']

    def submit(self, path, title, /, form_details=False, **values):
        """The two things a model does: open the page, then send one of its forms."""
        return (call('open_page', path=path),
                lambda m: call('submit_form', page=path, form=form_ref(m, title), values=values))

    def propose(self, text, path, title, /, chat=None, button='', **values):
        """A change prepared through the chat; returns the change card."""
        opened, send = self.submit(path, title, **values)
        if button:
            plain = send
            send = lambda m: self.with_button(plain(m), button)
        reply, script, chat = self.say(text, opened, send, **({'chat': chat} if chat else {}))
        self.assertTrue(reply['changes'], reply['text'])
        return reply['changes'][0]

    @staticmethod
    def with_button(turn, button):
        function = turn['tool_calls'][0]['function']
        function['arguments'] = json.dumps({**json.loads(function['arguments']), 'button': button})
        return turn

    def decide(self, change, verb='confirm'):
        r = self.post('bee_change', change['id'], verb)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def done(self, change):
        result = self.decide(change)
        self.assertEqual(result['change']['state'], 'done', result['message']['text'])
        return result

    def tomorrow(self):
        return (timezone.localtime() + timezone.timedelta(days=1)).strftime('%Y-%m-%dT11:00')
