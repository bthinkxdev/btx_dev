"""BEE in Team Chat: "@BEE what does Sona & Reshmi owe?" or "@BEE summarise this".

BEE only reads here. Questions go to the same read-only answering BEE uses on its own page (live business figures);
"summarise / catch me up" reads the recent messages of this conversation. BEE never creates, changes or deletes anything
from chat, and never touches invoices, payments, expenses or logs. Replies go into a thread under the question.
"""
from __future__ import annotations

import logging
import re

from django.utils import timezone

from . import render
from .models import MSG_SYSTEM, Message
from .services import name_of, post_bee

logger = logging.getLogger('teamchat')

SUMMARY_RE = re.compile(r'\b(summari[sz]e|summary|recap|catch me up|what did i miss|tl;?dr)\b', re.I)
SUMMARY_PROMPT = (
    'You are BEE, the assistant inside a small Indian company\'s team chat. Summarise the conversation below for a colleague '
    'who missed it. Use short bullet points: decisions made, open questions, who is doing what by when. Use the names as '
    'written. Do not invent anything that is not in the messages. Keep it under 150 words.')


def _question(msg) -> str:
    text = render.MENTION_RE.sub(lambda m: '' if m.group(2) == 'bee' else '@' + m.group(1), msg.body or '')
    text = render.PLAIN_BEE_RE.sub('', text)
    return render.plain(text, hide_records=False).strip(' ,:;-')


def _transcript(conv, parent_id=None, limit=60) -> list[str]:
    qs = Message.objects.filter(conversation=conv, deleted_at__isnull=True, purged_at__isnull=True).exclude(kind=MSG_SYSTEM)
    qs = qs.filter(parent_id=parent_id) if parent_id else qs.filter(parent__isnull=True)
    rows = list(qs.select_related('author').order_by('-id')[:limit])
    out = []
    for m in reversed(rows):
        who = name_of(m.author) if m.author else 'BEE'
        when = timezone.localtime(m.created_at).strftime('%d %b %H:%M')
        out.append(f'[{when}] {who}: {render.plain(m.body)[:500]}')
    return out


def summarise(conv, parent_id=None) -> str:
    from crm.core import llm
    lines = _transcript(conv, parent_id)
    if not lines:
        return 'There is nothing here to summarise yet.'
    try:
        text, _model = llm.complete([{'role': 'system', 'content': SUMMARY_PROMPT},
                                     {'role': 'user', 'content': '\n'.join(lines)[-12000:]}], max_tokens=400, temperature=0.2, timeout=35)
        return text.strip()
    except llm.LLMUnavailable:
        people = {}
        for line in lines:
            who = line.split('] ', 1)[-1].split(':', 1)[0]
            people[who] = people.get(who, 0) + 1
        top = ', '.join(f'{p} ({n})' for p, n in sorted(people.items(), key=lambda x: -x[1])[:6])
        return (f'I cannot reach the AI service right now, so here is the outline: {len(lines)} recent messages, from {top}. '
                f'The latest: "{lines[-1].split(": ", 1)[-1][:200]}"')


def reply(message_id: int) -> None:
    msg = Message.objects.select_related('conversation', 'author').filter(pk=message_id).first()
    if msg is None or msg.deleted_at:
        return
    conv = msg.conversation
    thread = msg.parent or msg
    question = _question(msg)
    try:
        if not question or SUMMARY_RE.search(question):
            answer = summarise(conv, msg.parent_id)
            meta = {'engine': 'summary'}
        else:
            from crm.modules.desk import assistant
            history = []
            if msg.parent_id:
                for m in Message.objects.filter(parent_id=msg.parent_id, id__lt=msg.pk).order_by('-id')[:6]:
                    history.insert(0, {'role': 'assistant' if m.kind == 'bee' else 'user', 'text': render.plain(m.body)})
            result = assistant.ask(question, history)
            answer = result.get('answer') or 'I could not find an answer to that.'
            meta = {'engine': result.get('engine', '')}
    except Exception:
        logger.exception('BEE reply in Team Chat failed')
        answer, meta = 'Sorry, something went wrong while I was working that out. Please ask again in a minute.', {'engine': 'error'}
    post_bee(conv, answer, parent=thread, meta={**meta, 'asked_by': msg.author_id, 'question': msg.pk})
