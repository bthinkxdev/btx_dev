"""The chat: each person's conversations are kept and carried on, replies are worked out step by step (`agent`), and a
prepared change runs only when it is confirmed (`changes`). Everything here answers in JSON to the BEE page.
"""
from __future__ import annotations

import logging
import re
from datetime import timedelta
from functools import wraps
from urllib.parse import quote

from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from crm.core import audit, permissions, ratelimit
from crm.core.views import json_body, staff_required
from crm.models import BeeChange, BeeChat, BeeFile, BeeMessage

from . import agent, changes
from .browse import Refused

logger = logging.getLogger('crm.desk')
MODULE = 'business_desk'

CHANGE_MINUTES = 30            # a prepared change can be confirmed for this long
STUCK_MINUTES = 5
CLAIM_SECONDS = 75             # longer than one step can take
CHATS_PER_PAGE, MESSAGES_PER_PAGE = 30, 40
MAX_TEXT = 4000
MAX_FILE_MB = 10
MAX_FILES = 8
SENDS_PER_MINUTE, UPLOADS_PER_MINUTE = 30, 30

YES = re.compile(r'^\W*(?:(?:yes|yeah|yep|yup|sure|okay|ok|please|bee)\W+)*(?:yes|yeah|yep|yup|sure|confirm(?:ed)?|go ahead|do it|'
                 r'proceed|save it|ok(?:ay)?)(?:\W+(?:please|bee|do it|go ahead|confirm|it|that|this|now|delete|archive|remove|'
                 r'the change))*\W*$', re.I)
NO = re.compile(r'^\W*(?:no|nope|cancel|don\'?t|do not|stop|never ?mind|discard)(?:\W+(?:thanks|thank you|please|bee|it|that|this|'
                r'do it|the change))*\W*$', re.I)


def can_change(user) -> bool:
    """Changing records through BEE needs the same approval right as accepting her suggestions."""
    return permissions.has_scope(user, MODULE, 'approve', 'company')


def _desk(view):
    """BEE works across the whole company, so company-wide access to her is required. Answers in JSON."""
    @wraps(view)
    @staff_required
    def wrapped(request, *args, **kwargs):
        if not (permissions.has_perm(request.user, MODULE, 'view') and permissions.has_scope(request.user, MODULE, 'view', 'company')):
            return JsonResponse({'ok': False, 'error': 'You do not have access to BEE.'}, status=403)
        return view(request, *args, **kwargs)
    return wrapped


def _error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({'ok': False, 'error': message}, status=status)


# ------------------------------------------------------------------ what the page is sent
def chat_json(chat: BeeChat) -> dict:
    return {'id': chat.pk, 'title': chat.title, 'pinned': chat.pinned, 'updated': chat.updated_at.isoformat()}


def change_json(change: BeeChange) -> dict:
    state, now = change.state, timezone.now()
    if state == 'pending' and change.expires_at <= now:
        state = 'expired'
    elif state == 'running' and change.decided_at and change.decided_at < now - timedelta(minutes=STUCK_MINUTES):
        state = 'unknown'
    return {'id': change.pk, 'state': state, 'title': change.title, 'record': change.record, 'lines': change.lines,
            'danger': change.danger, 'url': change.result_url}


def _without_bytes():
    return Prefetch('files', queryset=BeeFile.objects.defer('data'))


def message_json(m: BeeMessage) -> dict:
    meta = m.meta or {}
    files = m.files.all()
    if 'files' not in getattr(m, '_prefetched_objects_cache', {}):
        files = files.defer('data')
    return {'id': m.pk, 'role': m.role, 'text': m.text, 'state': m.state, 'created': m.created_at.isoformat(),
            'engine': meta.get('engine', ''), 'evidence': meta.get('evidence', []), 'suggestions': meta.get('suggestions', []),
            'progress': meta.get('progress', ''), 'url': meta.get('url', ''),
            'changes': [change_json(c) for c in m.changes.all()],
            'files': [{'id': f.pk, 'name': f.name, 'size': f.size} for f in files]}


def _say(chat: BeeChat, text: str, meta: dict | None = None, state: str = 'done') -> BeeMessage:
    reply = BeeMessage.objects.create(chat=chat, role='bee', text=text, meta=meta or {}, state=state)
    BeeChat.objects.filter(pk=chat.pk).update(updated_at=timezone.now())
    return reply


def _own_chat(user, pk) -> BeeChat:
    return get_object_or_404(BeeChat, pk=pk, user=user)


def _own_reply(user, pk) -> BeeMessage:
    return get_object_or_404(BeeMessage.objects.select_related('chat'), pk=pk, chat__user=user, role='bee')


# ------------------------------------------------------------------ conversations
@_desk
@require_GET
def chat_list(request):
    q = request.GET.get('q', '').strip()[:100]
    offset = int(request.GET['offset']) if request.GET.get('offset', '').isdigit() else 0
    qs = BeeChat.objects.filter(user=request.user)
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(pk__in=BeeMessage.objects.filter(chat__user=request.user, text__icontains=q)
                                                 .values('chat_id')))
    found = list(qs.order_by('-pinned', '-updated_at', '-pk')[offset:offset + CHATS_PER_PAGE + 1])
    return JsonResponse({'ok': True, 'chats': [chat_json(c) for c in found[:CHATS_PER_PAGE]], 'more': len(found) > CHATS_PER_PAGE})


@_desk
@require_GET
def chat_open(request, pk):
    chat = _own_chat(request.user, pk)
    qs = chat.messages.order_by('-id').defer('work').prefetch_related('changes', _without_bytes())
    if request.GET.get('before', '').isdigit():
        qs = qs.filter(id__lt=int(request.GET['before']))
    found = list(qs[:MESSAGES_PER_PAGE + 1])
    return JsonResponse({'ok': True, 'chat': chat_json(chat), 'older': len(found) > MESSAGES_PER_PAGE,
                         'messages': [message_json(m) for m in found[:MESSAGES_PER_PAGE][::-1]]})


@_desk
@require_POST
def chat_edit(request, pk, verb):
    chat = _own_chat(request.user, pk)
    data = json_body(request)
    if verb == 'rename':
        title = ' '.join(str(data.get('title') or '').split())[:120]
        if not title:
            return _error('Give the chat a name.')
        chat.title = title
        chat.save(update_fields=['title'])
    elif verb == 'pin':
        chat.pinned = bool(data.get('pinned'))
        chat.save(update_fields=['pinned'])
    elif verb == 'delete':
        # what was changed through the chat stays in the audit log; only the conversation goes
        chat.delete()
        return JsonResponse({'ok': True})
    else:
        return _error('Unknown action.')
    return JsonResponse({'ok': True, 'chat': chat_json(chat)})


def _title(text: str) -> str:
    text = ' '.join(text.split()) or 'New chat'
    return text if len(text) <= 60 else text[:60].rsplit(' ', 1)[0] + '…'


# ------------------------------------------------------------------ saying something
def _decide(request, change: BeeChange, verb: str) -> BeeMessage:
    """Carry out or drop a prepared change. The state moves once, so a double click or two tabs cannot repeat it."""
    chat, now = change.message.chat, timezone.now()
    new_state = 'cancelled' if verb == 'cancel' else 'running'
    moved = BeeChange.objects.filter(pk=change.pk, state='pending', expires_at__gt=now).update(state=new_state, decided_at=now)
    if not moved:
        return _say(chat, 'That one was already handled or has expired, so nothing new was changed. Ask me again if you still need it.',
                    {'change': change.pk})
    if verb == 'cancel':
        return _say(chat, 'Okay, I’ve dropped it. Nothing was changed.', {'change': change.pk, 'outcome': 'cancelled'})

    def failed(reason: str, text: str) -> BeeMessage:
        BeeChange.objects.filter(pk=change.pk).update(state='failed', result=reason[:1000])
        return _say(chat, text, {'change': change.pk, 'outcome': 'failed'})

    try:
        done = changes.execute(request, change.form, change.title, change.record, changes.file_source(request.user))
    except Refused as exc:
        return failed(str(exc), f'That didn’t go through, so nothing was changed. {exc}')
    except Exception:
        logger.exception('BEE could not carry out change %s', change.pk)
        return failed('error', 'Something went wrong and nothing was changed. Please try it on screen.')
    BeeChange.objects.filter(pk=change.pk).update(state='done', result=done['text'][:1000], result_url=done['url'][:500])
    return _say(chat, f"Done. {done['text']}", {'change': change.pk, 'outcome': 'done', 'url': done['url']})


def _answer_to_change(request, chat: BeeChat, question: BeeMessage, via: str) -> BeeMessage | None:
    """A yes or no to the change BEE has just proposed. "Yes" counts only straight after it, never to an older one."""
    last = chat.messages.filter(role='bee', id__lt=question.pk).order_by('-id').first()
    if last is None:
        return None
    change = (last.changes.filter(state='pending').order_by('-id').first()
              or BeeChange.objects.filter(pk=last.meta.get('about_change') or 0, message__chat=chat, state='pending').first())
    if change is None or change.expires_at <= timezone.now():
        return None
    if NO.match(question.text):
        return _decide(request, change, 'cancel')
    if not YES.match(question.text):
        return None
    if not can_change(request.user):
        return _say(chat, 'You can read through me, but changing records needs more access.')
    if via == 'voice' and change.danger and not re.search(r'\bconfirm', question.text, re.I):
        # a stray "yeah" in the room must not remove anything
        return _say(chat, 'This one removes or closes something, so say **confirm** to go ahead, or no to cancel.',
                    {'about_change': change.pk})
    return _decide(request, change, 'confirm')


def _stop(replies) -> None:
    replies.filter(state='working').update(state='stopped', text='Stopped. Nothing was changed.', work={}, claimed_until=None)


def _sent(chat: BeeChat, question: BeeMessage) -> JsonResponse:
    reply = chat.messages.filter(role='bee', id__gt=question.pk).order_by('id').first()
    return JsonResponse({'ok': True, 'chat': chat_json(chat), 'user': message_json(question),
                         'reply': message_json(reply) if reply else None})


@_desk
@require_POST
def send(request):
    data = json_body(request)
    text = str(data.get('text') or '').strip()[:MAX_TEXT]
    via = 'voice' if data.get('via') == 'voice' else 'text'
    nonce = re.sub(r'[^A-Za-z0-9-]', '', str(data.get('nonce') or ''))[:40]
    ids = data.get('files') if isinstance(data.get('files'), list) else []
    ids = [int(i) for i in ids if str(i).isdigit()][:MAX_FILES]
    files = list(BeeFile.objects.filter(pk__in=ids, user=request.user, message__isnull=True).defer('data'))
    if not text and not files:
        return _error('Type or say something first.')
    mine = BeeMessage.objects.filter(nonce=nonce, chat__user=request.user, role='user').select_related('chat') if nonce else None
    if mine is not None and mine.exists():            # the same message arrived twice
        return _sent(mine[0].chat, mine[0])
    if not ratelimit.hit('bee-send', str(request.user.pk), SENDS_PER_MINUTE, 60):
        return _error('That is a lot of messages at once. Give me a moment and try again.', 429)
    chat_id = data.get('chat')
    try:
        with transaction.atomic():
            if chat_id:
                chat = _own_chat(request.user, chat_id if str(chat_id).isdigit() else 0)
            else:
                chat = BeeChat.objects.create(user=request.user, title=_title(text or files[0].name))
            _stop(chat.messages)                      # moving on ends an unfinished reply
            question = BeeMessage.objects.create(chat=chat, role='user', text=text or 'Here are the files.',
                                                 meta={'via': via}, nonce=nonce)
            BeeFile.objects.filter(pk__in=[f.pk for f in files]).update(message=question)
            chat.updated_at = timezone.now()
            chat.save(update_fields=['updated_at'])
    except IntegrityError:
        first = BeeMessage.objects.select_related('chat').filter(nonce=nonce, chat__user=request.user).first()
        if first is None:
            return _error('That did not send. Please try again.', 409)
        return _sent(first.chat, first)
    audit.log('desk.asked', request.user, actor=request.user, changes={'q': question.text[:120], 'chat': chat.pk, 'via': via})
    if _answer_to_change(request, chat, question, via) is None:
        BeeMessage.objects.create(chat=chat, role='bee', state='working', work=agent.begin(chat, question),
                                  meta={'progress': 'Thinking'})
    return _sent(chat, question)


# ------------------------------------------------------------------ working out the reply
@_desk
@require_POST
def step(request, pk):
    reply = _own_reply(request.user, pk)
    if reply.state != 'working':
        return JsonResponse({'ok': True, 'message': message_json(reply), 'wait': 0})
    now = timezone.now()
    claimed = (BeeMessage.objects.filter(pk=reply.pk, state='working')
               .filter(Q(claimed_until__isnull=True) | Q(claimed_until__lt=now))
               .update(claimed_until=now + timedelta(seconds=CLAIM_SECONDS)))
    if not claimed:                                   # another tab is working on it
        return JsonResponse({'ok': True, 'message': message_json(reply), 'wait': 1.5})
    reply.refresh_from_db()
    try:
        outcome = agent.advance(request, reply.work, can_change(request.user))
    except Exception:
        logger.exception('BEE could not work on reply %s', reply.pk)
        outcome = agent.Step(True, 'Something went wrong while I was working on that. Nothing was changed. Please try again.',
                             state='failed')
    still_wanted = BeeMessage.objects.filter(pk=reply.pk, state='working')       # not stopped in the meantime
    if outcome.done:
        with transaction.atomic():
            saved = still_wanted.update(text=outcome.text, state=outcome.state, meta=outcome.meta, work={}, claimed_until=None)
            if saved and outcome.change:
                BeeChange.objects.filter(message__chat=reply.chat, state='pending').update(state='replaced')
                BeeChange.objects.create(message=reply, expires_at=timezone.now() + timedelta(minutes=CHANGE_MINUTES),
                                         **outcome.change)
            BeeChat.objects.filter(pk=reply.chat_id).update(updated_at=timezone.now())
    else:
        still_wanted.update(work=reply.work, meta={'progress': outcome.progress}, claimed_until=None)
    reply.refresh_from_db()
    return JsonResponse({'ok': True, 'message': message_json(reply), 'wait': outcome.wait})


@_desk
@require_POST
def stop(request, pk):
    reply = _own_reply(request.user, pk)
    _stop(BeeMessage.objects.filter(pk=reply.pk))
    reply.refresh_from_db()
    return JsonResponse({'ok': True, 'message': message_json(reply)})


@_desk
@require_POST
def retry(request, pk):
    reply = _own_reply(request.user, pk)
    chat = reply.chat
    question = chat.messages.filter(role='user', id__lt=reply.pk).order_by('-id').first()
    latest = chat.messages.order_by('-id').first()
    if reply.state not in ('failed', 'stopped') or question is None or latest.pk != reply.pk:
        return _error('Only the last unfinished reply can be tried again.')
    if not ratelimit.hit('bee-send', str(request.user.pk), SENDS_PER_MINUTE, 60):
        return _error('That is a lot of messages at once. Give me a moment and try again.', 429)
    with transaction.atomic():
        reply.delete()
        again = BeeMessage.objects.create(chat=chat, role='bee', state='working', work=agent.begin(chat, question),
                                          meta={'progress': 'Thinking'})
    return JsonResponse({'ok': True, 'message': message_json(again), 'replaced': pk})


# ------------------------------------------------------------------ confirm and cancel
@_desk
@require_POST
def change_decide(request, pk, verb):
    if verb not in ('confirm', 'cancel'):
        return _error('Unknown action.')
    if verb == 'confirm' and not can_change(request.user):
        return _error('You do not have permission to make changes through BEE.', 403)
    change = get_object_or_404(BeeChange.objects.select_related('message__chat'), pk=pk, message__chat__user=request.user)
    reply = _decide(request, change, verb)
    change.refresh_from_db()
    return JsonResponse({'ok': True, 'change': change_json(change), 'message': message_json(reply)})


# ------------------------------------------------------------------ attachments
@_desk
@require_POST
def file_upload(request):
    upload = request.FILES.get('file')
    if upload is None:
        return _error('Choose a file.')
    if upload.size > MAX_FILE_MB * 1024 * 1024:
        return _error(f'Files can be up to {MAX_FILE_MB} MB.')
    if not upload.size:
        return _error('That file is empty.')
    if not ratelimit.hit('bee-upload', str(request.user.pk), UPLOADS_PER_MINUTE, 60):
        return _error('That is a lot of files at once. Give me a moment and try again.', 429)
    unsent = BeeFile.objects.filter(user=request.user, message__isnull=True)
    unsent.filter(created_at__lt=timezone.now() - timedelta(days=1)).delete()
    if unsent.count() >= MAX_FILES:
        return _error(f'Send the {MAX_FILES} files you have attached before adding more.')
    name = re.sub(r'[\x00-\x1f\\/]+', ' ', upload.name or 'file').strip()[-200:] or 'file'
    stored = BeeFile.objects.create(user=request.user, name=name, content_type=(upload.content_type or '')[:100],
                                    size=upload.size, data=upload.read())
    return JsonResponse({'ok': True, 'file': {'id': stored.pk, 'name': stored.name, 'size': stored.size}})


@_desk
@require_GET
def file_download(request, pk):
    stored = get_object_or_404(BeeFile, pk=pk, user=request.user)
    response = HttpResponse(bytes(stored.data), content_type='application/octet-stream')
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(stored.name)}"
    response['X-Content-Type-Options'] = 'nosniff'
    return response
