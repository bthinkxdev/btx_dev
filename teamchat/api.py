"""The chat page's JSON endpoints. Every one checks the person is staff and may open the conversation; writes are POST
with the CSRF token. Errors come back as {"error": "..."} with a sentence the page can show as it is."""
from __future__ import annotations

from datetime import datetime
from functools import wraps

from django.contrib.auth import get_user_model
from django.db.models import Prefetch, Q
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from crm.core import permissions, ratelimit

from . import realtime, registry, serialize as ser, services as svc
from .models import (AUTO_POSTS, KIND_CHANNEL, KIND_DIRECT, KIND_PRIVATE, ChatSettings, Conversation, Membership, Mention,
                     Message, MessageFile, Poll, SavedItem, ScheduledMessage)

User = get_user_model()
SENDS_PER_MINUTE = 40


def chat_api(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({'error': 'Please sign in again.'}, status=401)
        if not svc.is_chat_user(request.user):
            return JsonResponse({'error': 'Team Chat is for staff only.'}, status=403)
        try:
            return view(request, *args, **kwargs)
        except svc.NotFound as exc:
            return JsonResponse({'error': str(exc)}, status=404)
        except svc.ChatError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
    return wrapped


def _conv(request, pk) -> Conversation:
    return svc.get_open(request.user, pk)


def _flag(v) -> bool:
    return str(v).lower() in ('1', 'true', 'yes', 'on')


def _when(raw):
    """A date and time typed in the browser (India time) -> an aware datetime, or None."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
    except ValueError:
        raise svc.ChatError('That date and time is not valid.') from None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _users(ids):
    clean = [int(i) for i in ids if str(i).isdigit()]
    return list(User.objects.filter(pk__in=clean, is_active=True))


# ---------------------------------------------------------------- the page's first load and its periodic check

@require_GET
@chat_api
def bootstrap(request):
    svc.ensure_defaults()
    u = request.user
    s = ChatSettings.get()
    people = list(svc.chat_users())
    presence = svc.status_of(people)
    return JsonResponse({
        'me': {**ser.person(u), 'is_admin': svc.is_chat_admin(u), 'is_owner': permissions.is_super_admin(u),
               'bee': s.bee_enabled and permissions.has_perm(u, 'business_desk', 'view'),
               'can_task': permissions.has_perm(u, 'studio', 'create')},
        'conversations': ser.sidebar(u),
        'people': [{**ser.person(p), 'presence': presence.get(p.pk)} for p in people],
        'reactions': svc.QUICK_REACTIONS,
        'auto_posts': [{'key': k, 'label': v} for k, v in AUTO_POSTS],
        'max_file_mb': s.max_file_mb,
        'calls': bool(s.call_base_url),
        'task_url': reverse('crm:studio_new') if permissions.has_perm(u, 'studio', 'create') else '',
    })


@require_GET
@chat_api
def sidebar(request):
    return JsonResponse({'conversations': ser.sidebar(request.user)})


@require_POST
@chat_api
def presence(request):
    """Fallback heartbeat when the live connection is not available: I am here (or away), looking at this conversation."""
    state = 'away' if request.POST.get('state') == 'away' else 'online'
    realtime.mark_online(request.user.pk, state)
    focus = request.POST.get('focus')
    realtime.set_focus(request.user.pk, int(focus) if focus and focus.isdigit() else None)
    return JsonResponse({'ok': True, 'conversations': ser.sidebar(request.user)})


@require_GET
@chat_api
def people(request):
    ppl = list(svc.chat_users())
    presence_map = svc.status_of(ppl)
    return JsonResponse({'people': [{**ser.person(p), 'presence': presence_map.get(p.pk)} for p in ppl]})


# ---------------------------------------------------------------- one conversation

@require_GET
@chat_api
def conversation(request, pk):
    conv = _conv(request, pk)
    m = svc.membership(request.user, conv)
    conv = (Conversation.objects.prefetch_related(Prefetch('memberships', queryset=Membership.objects.filter(left_at__isnull=True)
                                                           .select_related('user'))).get(pk=conv.pk))
    if m is not None:
        m = Membership.objects.filter(pk=m.pk).annotate(**svc.unread_q(request.user)).first()
    presence_map = svc.status_of([x.user_id for x in conv.memberships.all()]) if conv.kind == KIND_DIRECT else None
    return JsonResponse({'conversation': ser.conversation_json(conv, m, request.user, presence=presence_map, full=True)})


@chat_api
def messages(request, pk):
    conv = _conv(request, pk)
    if request.method == 'POST':
        if not ratelimit.hit('teamchat-send', str(request.user.pk), SENDS_PER_MINUTE, 60):
            raise svc.ChatError('You are sending very fast. Wait a few seconds.')
        voice = None
        if request.FILES.get('voice'):
            voice = (request.FILES['voice'], request.POST.get('seconds', 0))
        msg = svc.send(request.user, conv, request.POST.get('body', ''), parent_id=request.POST.get('parent') or None,
                       files=request.FILES.getlist('files'), voice=voice, urgent=_flag(request.POST.get('urgent')),
                       client_id=request.POST.get('client_id', ''))
        return JsonResponse({'message': ser.messages_json([ser._messages_qs().get(pk=msg.pk)], request.user)[0]})
    g = request.GET
    num = lambda k: int(g[k]) if g.get(k, '').isdigit() else None  # noqa: E731
    return JsonResponse(ser.page(conv, request.user, before=num('before'), after=num('after'), around=num('around'),
                                 parent=num('parent')))


@require_POST
@chat_api
def read(request, pk):
    conv = _conv(request, pk)
    upto = request.POST.get('upto')
    return JsonResponse({'upto': svc.mark_read(request.user, conv, int(upto) if upto and upto.isdigit() else None)})


@require_POST
@chat_api
def prefs(request, pk):
    conv = _conv(request, pk)
    starred = request.POST.get('starred')
    m = svc.set_prefs(request.user, conv, notify=request.POST.get('notify'), starred=None if starred is None else _flag(starred))
    return JsonResponse({'notify': m.notify, 'starred': m.starred})


@require_POST
@chat_api
def join(request, pk):
    svc.join(request.user, _conv(request, pk))
    return JsonResponse({'ok': True})


@require_POST
@chat_api
def leave(request, pk):
    svc.leave(request.user, _conv(request, pk))
    return JsonResponse({'ok': True})


@require_POST
@chat_api
def add_members(request, pk):
    n = svc.add_members(request.user, _conv(request, pk), _users(request.POST.getlist('users')))
    return JsonResponse({'added': n})


@require_POST
@chat_api
def remove_member(request, pk, user_id):
    svc.remove_member(request.user, _conv(request, pk), User.objects.get(pk=user_id))
    return JsonResponse({'ok': True})


@require_POST
@chat_api
def update(request, pk):
    p = request.POST
    conv = svc.update_channel(request.user, _conv(request, pk), name=p.get('name'), topic=p.get('topic'),
                              description=p.get('description'),
                              admins_only=_flag(p['admins_only']) if 'admins_only' in p else None,
                              auto_posts=p.getlist('auto_posts') if p.get('auto_posts_sent') else None)
    return JsonResponse({'ok': True, 'name': conv.name})


@require_POST
@chat_api
def archive(request, pk):
    svc.archive(request.user, _conv(request, pk), restore=_flag(request.POST.get('restore')))
    return JsonResponse({'ok': True})


@require_GET
@chat_api
def pins(request, pk):
    conv = _conv(request, pk)
    msgs = list(ser._messages_qs().filter(conversation=conv, pinned_at__isnull=False, deleted_at__isnull=True).order_by('-pinned_at')[:50])
    return JsonResponse({'messages': ser.messages_json(msgs, request.user)})


@require_GET
@chat_api
def files(request, pk):
    conv = _conv(request, pk)
    rows = (MessageFile.objects.filter(message__conversation=conv, message__deleted_at__isnull=True, message__purged_at__isnull=True)
            .select_related('message__author').order_by('-id')[:200])
    return JsonResponse({'files': [ser.file_json(f, request.user) for f in rows]})


@require_POST
@chat_api
def typing(request, pk):
    conv = _conv(request, pk)
    others = [uid for uid in conv.memberships.filter(left_at__isnull=True).values_list('user_id', flat=True) if uid != request.user.pk]
    realtime.notify_users(others, {'type': 'typing', 'id': conv.pk, 'user': ser.person(request.user),
                                   'parent': request.POST.get('parent') or None})
    return JsonResponse({'ok': True})


@require_POST
@chat_api
def call(request, pk):
    msg = svc.start_call(request.user, _conv(request, pk), video=request.POST.get('video', '1') != '0')
    return JsonResponse({'url': msg.meta['url'], 'message': msg.pk})


@require_POST
@chat_api
def poll(request, pk):
    p = request.POST
    msg = svc.create_poll(request.user, _conv(request, pk), p.get('question', ''), p.getlist('options'),
                          multiple=_flag(p.get('multiple')), anonymous=_flag(p.get('anonymous')))
    return JsonResponse({'message': msg.pk})


@require_POST
@chat_api
def schedule(request, pk):
    item = svc.schedule(request.user, _conv(request, pk), request.POST.get('body', ''), _when(request.POST.get('send_at')),
                        parent_id=request.POST.get('parent') or None)
    return JsonResponse({'id': item.pk, 'send_at': item.send_at.isoformat()})


@require_GET
@chat_api
def scheduled(request):
    rows = ScheduledMessage.objects.filter(author=request.user, sent_message__isnull=True, cancelled_at__isnull=True) \
        .select_related('conversation').order_by('send_at')[:100]
    return JsonResponse({'items': [{'id': r.pk, 'conversation': r.conversation_id, 'where': svc.conversation_title(r.conversation, request.user),
                                    'body': r.body[:300], 'send_at': r.send_at.isoformat(), 'error': r.error} for r in rows]})


@require_POST
@chat_api
def cancel_scheduled(request, item_id):
    ScheduledMessage.objects.filter(pk=item_id, author=request.user, sent_message__isnull=True).update(cancelled_at=timezone.now())
    return JsonResponse({'ok': True})


@require_POST
@chat_api
def export(request, pk):
    from django.http import HttpResponse
    conv = Conversation.objects.filter(pk=pk).first()
    if conv is None:
        raise svc.ChatError('This conversation does not exist.')
    data = svc.export(request.user, conv, request.POST.get('reason', ''))
    resp = HttpResponse(data, content_type='text/csv; charset=utf-8')
    resp['Content-Disposition'] = f'attachment; filename="team-chat-{conv.pk}-{timezone.localdate():%Y%m%d}.csv"'
    return resp


# ---------------------------------------------------------------- one message

@require_GET
@chat_api
def message(request, msg_id):
    msg = svc.get_message(request.user, msg_id)
    return JsonResponse({'message': ser.messages_json([ser._messages_qs().get(pk=msg.pk)], request.user)[0]})


@require_POST
@chat_api
def message_edit(request, msg_id):
    msg = svc.edit(request.user, svc.get_message(request.user, msg_id), request.POST.get('body', ''))
    return JsonResponse({'message': ser.messages_json([ser._messages_qs().get(pk=msg.pk)], request.user)[0]})


@require_POST
@chat_api
def message_delete(request, msg_id):
    svc.delete(request.user, svc.get_message(request.user, msg_id))
    return JsonResponse({'ok': True})


@require_POST
@chat_api
def message_react(request, msg_id):
    added = svc.react(request.user, svc.get_message(request.user, msg_id), request.POST.get('emoji', ''))
    return JsonResponse({'added': added})


@require_POST
@chat_api
def message_pin(request, msg_id):
    svc.pin(request.user, svc.get_message(request.user, msg_id), on=_flag(request.POST.get('on', '1')))
    return JsonResponse({'ok': True})


@require_POST
@chat_api
def message_save(request, msg_id):
    msg = svc.get_message(request.user, msg_id)
    item = svc.save_item(request.user, msg, on=_flag(request.POST.get('on', '1')), remind_at=_when(request.POST.get('remind_at')))
    return JsonResponse({'saved': item is not None, 'remind_at': item.remind_at.isoformat() if item and item.remind_at else None})


@require_POST
@chat_api
def message_forward(request, msg_id):
    msg = svc.get_message(request.user, msg_id)
    target = _conv(request, request.POST.get('target', '0'))
    new = svc.forward(request.user, msg, target, request.POST.get('note', ''))
    return JsonResponse({'message': new.pk, 'conversation': target.pk})


@require_GET
@chat_api
def message_history(request, msg_id):
    msg = svc.get_message(request.user, msg_id)
    if msg.author_id != request.user.pk and not svc.is_chat_admin(request.user):
        raise svc.ChatError('Only the author and administrators can see earlier versions.')
    return JsonResponse({'edits': [{'body': e.body, 'at': e.changed_at.isoformat(), 'action': e.get_action_display(),
                                    'by': svc.name_of(e.changed_by)} for e in msg.edits.select_related('changed_by')]})


@require_GET
@chat_api
def message_task(request, msg_id):
    """Open the Task Centre's new-task form with this message filled in."""
    from urllib.parse import urlencode
    from django.shortcuts import redirect
    from . import render
    msg = svc.get_message(request.user, msg_id)
    permissions.require(request.user, 'studio', 'create', request)
    text = render.plain(msg.body, hide_records=False)
    link = request.build_absolute_uri(svc.message_url(msg))
    q = urlencode({'title': text[:120] or 'Task from Team Chat', 'description': f'{text}\n\nFrom Team Chat: {link}'[:4000]})
    return redirect(reverse('crm:studio_new') + '?' + q)


@require_POST
@chat_api
def poll_vote(request, poll_id):
    p = Poll.objects.select_related('message__conversation').filter(pk=poll_id).first()
    if p is None or not svc.can_open(request.user, p.message.conversation):
        raise svc.ChatError('This poll does not exist.')
    svc.vote(request.user, p, request.POST.getlist('options'))
    return JsonResponse({'ok': True})


@require_POST
@chat_api
def poll_close(request, poll_id):
    p = Poll.objects.select_related('message__conversation').filter(pk=poll_id).first()
    if p is None or not svc.can_open(request.user, p.message.conversation):
        raise svc.ChatError('This poll does not exist.')
    svc.close_poll(request.user, p)
    return JsonResponse({'ok': True})


# ---------------------------------------------------------------- finding and starting conversations

@require_GET
@chat_api
def channels(request):
    mine = set(Membership.objects.filter(user=request.user, left_at__isnull=True).values_list('conversation_id', flat=True))
    rows = Conversation.objects.filter(Q(kind=KIND_CHANNEL) | Q(kind=KIND_PRIVATE, pk__in=mine))
    if not _flag(request.GET.get('archived')):
        rows = rows.filter(archived_at__isnull=True)
    term = request.GET.get('q', '').strip().lower().lstrip('#')
    if term:
        rows = rows.filter(Q(name__icontains=term) | Q(topic__icontains=term))
    from django.db.models import Count
    rows = rows.annotate(n=Count('memberships', filter=Q(memberships__left_at__isnull=True))).order_by('name')[:200]
    return JsonResponse({'channels': [{'id': c.pk, 'name': c.name, 'topic': c.topic, 'private': c.kind == KIND_PRIVATE,
                                       'members': c.n, 'member': c.pk in mine, 'archived': bool(c.archived_at)} for c in rows]})


@require_POST
@chat_api
def channel_new(request):
    p = request.POST
    conv = svc.create_channel(request.user, p.get('name', ''), private=_flag(p.get('private')), topic=p.get('topic', ''),
                              members=_users(p.getlist('members')))
    return JsonResponse({'id': conv.pk})


@require_POST
@chat_api
def direct(request):
    people = _users(request.POST.getlist('users'))
    if not people:
        raise svc.ChatError('Choose who to message.')
    conv = svc.open_direct(request.user, people[0]) if len(people) == 1 else svc.open_group(request.user, people)
    return JsonResponse({'id': conv.pk})


@require_GET
@chat_api
def record_open(request, kind, object_id):
    conv = svc.record_thread(request.user, kind, object_id, create=_flag(request.GET.get('create', '1')))
    return JsonResponse({'id': conv.pk if conv else None})


@require_GET
@chat_api
def record_count(request, kind, object_id):
    k = registry.get_kind(kind)
    obj = k.get(object_id) if k else None
    if not (k and k.can_view(request.user, obj)):
        return JsonResponse({'count': 0})
    return JsonResponse({'count': svc.thread_count(kind, object_id)})


@require_GET
@chat_api
def mention_options(request):
    """People (and teams, @everyone, @BEE) for the @ list."""
    from crm.models import Team
    term = request.GET.get('q', '').strip().lower()
    conv = None
    if request.GET.get('c', '').isdigit():
        conv = Conversation.objects.filter(pk=request.GET['c']).first()
    in_conv = set(conv.memberships.filter(left_at__isnull=True).values_list('user_id', flat=True)) if conv else set()
    out = []
    for p in svc.chat_users():
        name = svc.name_of(p)
        if term and term not in name.lower() and term not in p.username.lower():
            continue
        if conv is not None and conv.kind not in (KIND_CHANNEL, 'record') and p.pk not in in_conv:
            continue                                  # private conversations: only the people in them
        out.append({'type': 'user', 'id': p.pk, 'label': name, 'token': f'@[{name}](user:{p.pk})', 'here': p.pk in in_conv,
                    **{k: v for k, v in ser.person(p).items() if k in ('initials', 'color')}})
    out.sort(key=lambda x: (not x['here'], x['label']))
    extras = []
    if conv is None or conv.kind != KIND_DIRECT:
        if not term or term in 'everyone here channel':
            extras.append({'type': 'all', 'label': 'everyone here', 'token': '@[everyone here](all)', 'hint': 'Alert everyone in this conversation'})
        for t in Team.objects.all():
            if not term or term in t.name.lower():
                extras.append({'type': 'team', 'id': t.pk, 'label': t.name, 'token': f'@[{t.name}](team:{t.pk})', 'hint': 'Alert the team'})
    if ChatSettings.get().bee_enabled and permissions.has_perm(request.user, 'business_desk', 'view') and (not term or term in 'bee'):
        extras.append({'type': 'bee', 'label': 'BEE', 'token': '@[BEE](bee)', 'hint': 'Ask the AI assistant'})
    return JsonResponse({'options': (out[:12] + extras)[:20]})


@require_GET
@chat_api
def record_options(request):
    return JsonResponse({'records': registry.search(request.user, request.GET.get('q', ''))})


@require_GET
@chat_api
def search(request):
    g = request.GET
    conv = _conv(request, g['c']) if g.get('c', '').isdigit() else None
    author = User.objects.filter(pk=g['from']).first() if g.get('from', '').isdigit() else None
    try:
        after = datetime.fromisoformat(g['after']).date() if g.get('after') else None
        before = datetime.fromisoformat(g['before']).date() if g.get('before') else None
    except ValueError:
        raise svc.ChatError('Use a valid date.') from None
    msgs = svc.search(request.user, g.get('q', ''), conversation=conv, author=author, has_file=_flag(g.get('has_file')),
                      after=after, before=before)
    return JsonResponse({'results': ser.search_json(msgs, request.user)})


@require_GET
@chat_api
def saved(request):
    items = SavedItem.objects.filter(user=request.user).select_related('message__conversation', 'message__author')[:100]
    out = []
    for it in items:
        if not svc.can_open(request.user, it.message.conversation):
            continue
        out.append({'id': it.pk, 'remind_at': it.remind_at.isoformat() if it.remind_at else None, 'reminded': bool(it.reminded_at),
                    **ser.search_json([it.message], request.user)[0]})
    return JsonResponse({'items': out})


@require_GET
@chat_api
def activity(request):
    """Recent mentions of me, and new replies in threads I am part of."""
    u = request.user
    mine = list(Membership.objects.filter(user=u, left_at__isnull=True).values_list('conversation_id', flat=True))
    mention_ids = Mention.objects.filter(Q(user=u) | Q(kind='channel'), message__conversation_id__in=mine) \
        .values_list('message_id', flat=True)
    my_threads = Message.objects.filter(Q(author=u, reply_count__gt=0) | Q(replies__author=u), conversation_id__in=mine).values('pk')
    msgs = (Message.objects.filter(Q(pk__in=mention_ids) | Q(parent_id__in=my_threads), deleted_at__isnull=True)
            .exclude(author=u).select_related('conversation', 'author').distinct().order_by('-id')[:60])
    return JsonResponse({'results': ser.search_json(list(msgs), u)})
