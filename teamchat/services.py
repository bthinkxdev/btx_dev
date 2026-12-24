"""Team Chat rules: who may open and post where, sending and changing messages, alerts, and the default channels.

Views and the live connection only call these functions; nothing else writes chat data.
"""
from __future__ import annotations

import csv
import io
import logging
import re
import secrets
import threading
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from crm.core import audit, permissions

from . import realtime, registry, render
from .models import (KIND_CHANNEL, KIND_DIRECT, KIND_GROUP, KIND_PRIVATE, KIND_RECORD, MSG_AUTO, MSG_BEE, MSG_POLL,
                     MSG_SYSTEM, MSG_USER, NOTIFY_ALL, NOTIFY_MENTIONS, NOTIFY_NONE, AUTO_POSTS, ChatSettings, Conversation,
                     Membership, Mention, Message, MessageEdit, Poll, PollVote, Reaction, RecordLink, SavedItem, ScheduledMessage)

logger = logging.getLogger('teamchat')
User = get_user_model()

MAX_BODY = 8000
MAX_GROUP = 12
NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{1,39}$')
QUICK_REACTIONS = ['👍', '❤️', '😂', '🎉', '👀', '✅', '🙏', '🔥']
GENERAL, ANNOUNCEMENTS = 'general', 'announcements'
PAGE = 50


class ChatError(Exception):
    """Something the person can fix. The message is safe to show them."""


class NotFound(ChatError):
    """Something this person may not see: answered as "not found", never as "forbidden", so its existence is not given away."""


# ---------------------------------------------------------------- who is part of chat

def is_chat_user(user) -> bool:
    """Staff only. A client's login never sees Team Chat."""
    return bool(user and user.is_authenticated and user.is_active and not permissions.is_client(user)
                and user.has_usable_password())


def chat_users():
    """Everyone who uses Team Chat: active staff with a password (not client logins, not service accounts)."""
    from crm.models import ClientAccess
    return (User.objects.filter(is_active=True).exclude(password__startswith='!')
            .exclude(pk__in=ClientAccess.objects.values('user_id')).order_by('first_name', 'username'))


def is_chat_admin(user) -> bool:
    return permissions.is_super_admin(user) or permissions.has_perm(user, 'settings', 'configure')


def name_of(user) -> str:
    if user is None:
        return 'Someone'
    return user.get_full_name() or user.username


def initials(user) -> str:
    n = name_of(user).split()
    return ''.join(p[0] for p in n[:2]).upper() or '?'


# ---------------------------------------------------------------- access

def membership(user, conv) -> Membership | None:
    if user is None or not user.is_authenticated:
        return None
    return Membership.objects.filter(conversation=conv, user=user, left_at__isnull=True).first()


def record_of(conv):
    kind = registry.get_kind(conv.record_kind)
    return (kind, kind.get(conv.object_id)) if kind else (None, None)


def can_open(user, conv) -> bool:
    if not is_chat_user(user):
        return False
    if conv.kind == KIND_CHANNEL:
        return True
    if conv.kind == KIND_RECORD:
        kind, obj = record_of(conv)
        return bool(kind and kind.can_view(user, obj))
    return membership(user, conv) is not None


def can_post(user, conv, m: Membership | None = None) -> bool:
    if conv.archived_at or not can_open(user, conv):
        return False
    if conv.admins_only_posting:
        m = m or membership(user, conv)
        return bool(permissions.is_super_admin(user) or (m and m.is_owner))
    return True


def can_manage(user, conv) -> bool:
    """Rename, change the topic, archive, remove people, switch automatic posts."""
    if is_chat_admin(user):
        return True
    m = membership(user, conv)
    return bool(m and m.is_owner and conv.is_channel and not conv.is_default and conv.team_id is None)


def get_open(user, pk) -> Conversation:
    conv = Conversation.objects.filter(pk=pk).first()
    if conv is None or not can_open(user, conv):
        raise NotFound('This conversation does not exist or you are not part of it.')
    return conv


def visible_conversations(user):
    """Conversations in this person's list: the ones they are in (closed direct messages left out)."""
    return Conversation.objects.filter(memberships__user=user, memberships__left_at__isnull=True,
                                       memberships__hidden=False)


# ---------------------------------------------------------------- membership

def _join(conv, user, *, owner=False, notify=None) -> Membership:
    m, created = Membership.objects.get_or_create(conversation=conv, user=user, defaults={
        'is_owner': owner, 'notify': notify or _default_notify(conv), 'last_read_id': conv.last_message_id})
    if not created and (m.left_at or m.hidden):
        m.left_at, m.hidden = None, False
        m.last_read_id = max(m.last_read_id, conv.last_message_id)
        m.save(update_fields=['left_at', 'hidden', 'last_read_id'])
    return m


def _default_notify(conv) -> str:
    return NOTIFY_ALL if conv.kind in (KIND_DIRECT, KIND_GROUP) else NOTIFY_MENTIONS


def _note(conv, text: str, actor=None) -> Message:
    """A small grey line in the conversation: "Veena added Abhinav"."""
    return _create_message(conv, None, text, kind=MSG_SYSTEM, meta={'actor': actor.pk if actor else None})


def join(user, conv) -> Membership:
    if conv.kind != KIND_CHANNEL and conv.kind != KIND_RECORD:
        raise ChatError('This conversation is private. Ask someone in it to add you.')
    if not can_open(user, conv):
        raise ChatError('You cannot join this conversation.')
    with transaction.atomic():
        was = membership(user, conv)
        m = _join(conv, user)
        if was is None and conv.kind == KIND_CHANNEL:
            _note(conv, f'{name_of(user)} joined.', user)
    return m


def leave(user, conv) -> None:
    m = membership(user, conv)
    if m is None:
        return
    if conv.is_default or conv.team_id:
        raise ChatError('Everyone stays in this channel. You can mute it instead.')
    with transaction.atomic():
        if conv.kind == KIND_DIRECT:
            m.hidden = True
            m.save(update_fields=['hidden'])
            return
        m.left_at = timezone.now()
        m.save(update_fields=['left_at'])
        if conv.kind in (KIND_CHANNEL, KIND_PRIVATE, KIND_GROUP):
            _note(conv, f'{name_of(user)} left.', user)
    realtime.notify_users([user.pk], {'type': 'conversation', 'id': conv.pk})


def add_members(actor, conv, users) -> int:
    if conv.kind in (KIND_DIRECT, KIND_RECORD) or conv.is_default or conv.team_id:
        raise ChatError('People cannot be added to this conversation by hand.')
    if membership(actor, conv) is None and not is_chat_admin(actor):
        raise ChatError('Only people in this conversation can add others.')
    if conv.archived_at:
        raise ChatError('This channel is archived.')
    added = []
    with transaction.atomic():
        for u in users:
            if not is_chat_user(u) or membership(u, conv):
                continue
            if conv.kind == KIND_GROUP and conv.memberships.filter(left_at__isnull=True).count() >= MAX_GROUP:
                raise ChatError(f'A group chat holds up to {MAX_GROUP} people. Make a private channel instead.')
            _join(conv, u)
            added.append(u)
        if added:
            if conv.kind == KIND_GROUP:
                conv.direct_key = None          # it is no longer the same group of people
                conv.save(update_fields=['direct_key'])
            _note(conv, f'{name_of(actor)} added {", ".join(name_of(u) for u in added)}.', actor)
    realtime.notify_users([u.pk for u in added], {'type': 'conversation', 'id': conv.pk})
    return len(added)


def remove_member(actor, conv, user) -> None:
    if not can_manage(actor, conv) or conv.kind not in (KIND_CHANNEL, KIND_PRIVATE):
        raise ChatError('You cannot remove people from this conversation.')
    m = membership(user, conv)
    if m is None:
        return
    with transaction.atomic():
        m.left_at = timezone.now()
        m.save(update_fields=['left_at'])
        _note(conv, f'{name_of(actor)} removed {name_of(user)}.', actor)
        audit.log('chat.member_removed', actor=actor, object_type='teamchat.conversation', object_id=str(conv.pk),
                  object_repr=str(conv), changes={'user': user.username})
    realtime.notify_users([user.pk], {'type': 'conversation', 'id': conv.pk})


def set_prefs(user, conv, *, notify=None, starred=None) -> Membership:
    m = membership(user, conv)
    if m is None:
        m = join(user, conv)
    fields = []
    if notify in (NOTIFY_ALL, NOTIFY_MENTIONS, NOTIFY_NONE):
        m.notify = notify
        fields.append('notify')
    if starred is not None:
        m.starred = bool(starred)
        fields.append('starred')
    if fields:
        m.save(update_fields=fields)
    return m


def mark_read(user, conv, upto: int | None = None) -> int:
    """Everything up to this message is read. Returns the new read position."""
    m = membership(user, conv)
    if m is None:
        return 0
    upto = conv.last_message_id if upto is None else min(int(upto), conv.last_message_id)
    if upto > m.last_read_id:
        Membership.objects.filter(pk=m.pk, last_read_id__lt=upto).update(last_read_id=upto)
        forget_badge([user.pk])
        from crm.models import Notification
        Notification.objects.filter(user=user, read_at__isnull=True, event_type='chat',
                                    url__startswith=f'/crm/chat/c/{conv.pk}/').update(read_at=timezone.now())
        realtime.notify_users([user.pk], {'type': 'read', 'id': conv.pk, 'upto': upto})
        others = list(conv.memberships.filter(left_at__isnull=True).exclude(user=user).values_list('user_id', flat=True)) \
            if conv.kind in (KIND_DIRECT, KIND_GROUP) else []
        if others:
            realtime.notify_users(others, {'type': 'seen', 'id': conv.pk, 'user': user.pk, 'upto': upto})
    return max(upto, m.last_read_id)


# ---------------------------------------------------------------- making conversations

def clean_name(raw: str) -> str:
    name = re.sub(r'[^a-z0-9_-]+', '-', (raw or '').strip().lower().lstrip('#')).strip('-')[:40]
    if not NAME_RE.match(name):
        raise ChatError('Use 2–40 letters, numbers, dashes or underscores for the channel name.')
    return name


def create_channel(actor, name: str, *, private=False, topic='', members=()) -> Conversation:
    if not is_chat_user(actor):
        raise ChatError('Only staff can make channels.')
    name = clean_name(name)
    if Conversation.objects.filter(kind__in=[KIND_CHANNEL, KIND_PRIVATE], name=name, archived_at__isnull=True).exists():
        raise ChatError(f'There is already a channel called #{name}.')
    try:
        with transaction.atomic():
            conv = Conversation.objects.create(kind=KIND_PRIVATE if private else KIND_CHANNEL, name=name, topic=topic[:250],
                                               created_by=actor)
            _join(conv, actor, owner=True)
            for u in members:
                if is_chat_user(u) and u.pk != actor.pk:
                    _join(conv, u)
            _note(conv, f'{name_of(actor)} made this channel.', actor)
            audit.log('chat.channel_created', actor=actor, object_type='teamchat.conversation', object_id=str(conv.pk),
                      object_repr=f'#{name}', changes={'private': private})
    except IntegrityError:
        raise ChatError(f'There is already a channel called #{name}.') from None
    realtime.notify_users([u.pk for u in members] + [actor.pk], {'type': 'conversation', 'id': conv.pk})
    return conv


def update_channel(actor, conv, *, name=None, topic=None, description=None, admins_only=None, auto_posts=None) -> Conversation:
    if not can_manage(actor, conv):
        raise ChatError('Only the channel owner or an administrator can change this.')
    changes, notes = {}, []
    if name is not None and conv.is_channel and not conv.is_default and conv.team_id is None:
        new = clean_name(name)
        if new != conv.name:
            if Conversation.objects.filter(kind__in=[KIND_CHANNEL, KIND_PRIVATE], name=new, archived_at__isnull=True).exclude(pk=conv.pk).exists():
                raise ChatError(f'There is already a channel called #{new}.')
            changes['name'] = [conv.name, new]
            notes.append(f'renamed the channel to #{new}')
            conv.name = new
    if topic is not None and topic.strip() != conv.topic:
        changes['topic'] = [conv.topic, topic.strip()[:250]]
        conv.topic = topic.strip()[:250]
        notes.append(f'set the topic: {conv.topic}' if conv.topic else 'cleared the topic')
    if description is not None:
        conv.description = description.strip()[:1000]
    if admins_only is not None and is_chat_admin(actor):
        conv.admins_only_posting = bool(admins_only)
        changes['admins_only_posting'] = conv.admins_only_posting
    if auto_posts is not None:
        allowed = {k for k, _ in AUTO_POSTS}
        conv.auto_posts = [k for k in auto_posts if k in allowed]
        changes['auto_posts'] = conv.auto_posts
    with transaction.atomic():
        conv.save()
        for n in notes:
            _note(conv, f'{name_of(actor)} {n}.', actor)
        if changes:
            audit.log('chat.channel_changed', actor=actor, object_type='teamchat.conversation', object_id=str(conv.pk),
                      object_repr=str(conv), changes=changes)
    _tell_members(conv, {'type': 'conversation', 'id': conv.pk})
    return conv


def archive(actor, conv, restore=False) -> None:
    if not can_manage(actor, conv) or conv.is_default or conv.team_id:
        raise ChatError('This channel cannot be archived.')
    with transaction.atomic():
        conv.archived_at = None if restore else timezone.now()
        if restore and Conversation.objects.filter(kind__in=[KIND_CHANNEL, KIND_PRIVATE], name=conv.name,
                                                   archived_at__isnull=True).exclude(pk=conv.pk).exists():
            raise ChatError(f'A newer channel is already called #{conv.name}. Rename that one first.')
        conv.save(update_fields=['archived_at'])
        _note(conv, f'{name_of(actor)} {"brought back" if restore else "archived"} this channel.', actor)
        audit.log('chat.channel_restored' if restore else 'chat.channel_archived', actor=actor, object_type='teamchat.conversation',
                  object_id=str(conv.pk), object_repr=str(conv))
    _tell_members(conv, {'type': 'conversation', 'id': conv.pk})


def open_direct(actor, other) -> Conversation:
    if not is_chat_user(other):
        raise ChatError('This person cannot be messaged in Team Chat.')
    if other.pk == actor.pk:
        key = f'{actor.pk}-{actor.pk}'          # a private notepad: messages to yourself
    else:
        a, b = sorted([actor.pk, other.pk])
        key = f'{a}-{b}'
    with transaction.atomic():
        conv, created = Conversation.objects.get_or_create(direct_key=key, defaults={'kind': KIND_DIRECT, 'created_by': actor})
        _join(conv, actor)
        if other.pk != actor.pk:
            _join(conv, other)
    return conv


def open_group(actor, users) -> Conversation:
    people = {u.pk: u for u in users if is_chat_user(u)}
    people[actor.pk] = actor
    if len(people) == 2:
        other = next(u for pk, u in people.items() if pk != actor.pk)
        return open_direct(actor, other)
    if len(people) < 2:
        raise ChatError('Choose at least one person.')
    if len(people) > MAX_GROUP:
        raise ChatError(f'A group chat holds up to {MAX_GROUP} people. Make a private channel instead.')
    key = 'g:' + '.'.join(str(pk) for pk in sorted(people))
    if len(key) > 40:
        key = 'g:' + secrets.token_hex(8)
    with transaction.atomic():
        conv, created = Conversation.objects.get_or_create(direct_key=key, defaults={'kind': KIND_GROUP, 'created_by': actor})
        for u in people.values():
            _join(conv, u)
    if created:
        realtime.notify_users(list(people), {'type': 'conversation', 'id': conv.pk})
    return conv


def record_thread(actor, kind_key: str, object_id, *, create=True) -> Conversation | None:
    """The discussion that belongs to a CRM record. Anyone who may open the record may read and join it."""
    kind = registry.get_kind(kind_key)
    obj = kind.get(object_id) if kind else None
    if kind is None or not kind.can_view(actor, obj):
        raise ChatError('This record does not exist or you do not have access to it.')
    conv = Conversation.objects.filter(kind=KIND_RECORD, record_kind=kind.key, object_id=str(obj.pk)).first()
    if conv is None and create:
        from django.contrib.contenttypes.models import ContentType
        try:
            with transaction.atomic():
                conv = Conversation.objects.create(kind=KIND_RECORD, record_kind=kind.key, object_id=str(obj.pk), created_by=actor,
                                                   content_type=ContentType.objects.get_for_model(kind.Model),
                                                   name=kind.title(obj)[:80])
        except IntegrityError:
            conv = Conversation.objects.get(kind=KIND_RECORD, record_kind=kind.key, object_id=str(obj.pk))
    if conv is not None and create:
        _join(conv, actor)
    return conv


def thread_count(kind_key: str, object_id) -> int:
    conv = Conversation.objects.filter(kind=KIND_RECORD, record_kind=kind_key, object_id=str(object_id)).first()
    return conv.messages.filter(deleted_at__isnull=True, kind__in=[MSG_USER, MSG_BEE, MSG_POLL]).count() if conv else 0


# ---------------------------------------------------------------- the channels everyone has

_defaults_checked = {'at': None}


def ensure_defaults(force: bool = False) -> int:
    """#general and #announcements with everyone, one private channel per CRM team with its people, and nobody who has left.
    Cheap to call: it does the work at most every few minutes per process unless forced. Returns changes made."""
    now = timezone.now()
    if not force and _defaults_checked['at'] and now - _defaults_checked['at'] < timedelta(minutes=5):
        return 0
    _defaults_checked['at'] = now
    from crm.models import Team, UserProfile
    changes = 0
    staff = list(chat_users())
    staff_ids = {u.pk for u in staff}
    with transaction.atomic():
        for name, topic, admins_only in ((GENERAL, 'Everyone at the company. Say hello, share news.', False),
                                         (ANNOUNCEMENTS, 'Company announcements. Only administrators post here.', True)):
            conv = Conversation.objects.filter(kind=KIND_CHANNEL, is_default=True, name=name).first()
            if conv is None:
                conv = Conversation.objects.filter(kind=KIND_CHANNEL, name=name, archived_at__isnull=True).first()
                if conv is None:
                    conv = Conversation.objects.create(kind=KIND_CHANNEL, name=name, topic=topic, is_default=True,
                                                       admins_only_posting=admins_only)
                else:
                    conv.is_default, conv.admins_only_posting = True, admins_only
                    conv.save(update_fields=['is_default', 'admins_only_posting'])
                changes += 1
            have = set(conv.memberships.filter(left_at__isnull=True).values_list('user_id', flat=True))
            for u in staff:
                if u.pk not in have:
                    _join(conv, u, notify=NOTIFY_ALL if admins_only else NOTIFY_MENTIONS)
                    changes += 1
        teams = Team.objects.all()
        for team in teams:
            conv = Conversation.objects.filter(team=team).first()
            if conv is None:
                base = clean_name(team.name) if NAME_RE.match(re.sub(r'[^a-z0-9_-]+', '-', team.name.lower()).strip('-')[:40] or '') \
                    else f'team-{team.pk}'
                name, n = base, 1
                while Conversation.objects.filter(kind__in=[KIND_CHANNEL, KIND_PRIVATE], name=name, archived_at__isnull=True).exists():
                    n += 1
                    name = f'{base[:36]}-{n}'
                conv = Conversation.objects.create(kind=KIND_PRIVATE, name=name, team=team, topic=f'The {team.name} team.')
                changes += 1
            want = set(UserProfile.objects.filter(team=team, user__in=staff_ids).values_list('user_id', flat=True))
            if team.manager_id and team.manager_id in staff_ids:
                want.add(team.manager_id)
            have = {m.user_id: m for m in conv.memberships.filter(left_at__isnull=True)}
            for uid in want - set(have):
                _join(conv, User.objects.get(pk=uid), owner=uid == team.manager_id)
                changes += 1
            for uid in set(have) - want:
                m = have[uid]
                m.left_at = now
                m.save(update_fields=['left_at'])
                changes += 1
        # People who left the company or lost access: out of every conversation, their messages stay.
        gone = Membership.objects.filter(left_at__isnull=True).exclude(user__in=staff_ids)
        changes += gone.update(left_at=now)
    return changes


# ---------------------------------------------------------------- messages

def _create_message(conv, author, body, *, kind=MSG_USER, meta=None, parent=None, urgent=False, client_id='') -> Message:
    msg = Message.objects.create(conversation=conv, author=author, kind=kind, body=body, meta=meta or {}, parent=parent,
                                 urgent=urgent, client_id=client_id[:40])
    if parent is None:
        Conversation.objects.filter(pk=conv.pk).update(last_message_id=msg.pk, last_message_at=msg.created_at)
        conv.last_message_id, conv.last_message_at = msg.pk, msg.created_at
        Membership.objects.filter(conversation=conv, hidden=True, left_at__isnull=True).update(hidden=False)
    else:
        Message.objects.filter(pk=parent.pk).update(reply_count=F('reply_count') + 1, last_reply_at=msg.created_at)
    if author is not None and parent is None:
        Membership.objects.filter(conversation=conv, user=author, last_read_id__lt=msg.pk).update(last_read_id=msg.pk)
    _tell_members(conv, {'type': 'message', 'id': conv.pk, 'message': msg.pk, 'parent': parent.pk if parent else None})
    return msg


def _tell_members(conv, event: dict, extra=()) -> None:
    ids = list(conv.memberships.filter(left_at__isnull=True).values_list('user_id', flat=True)) + list(extra)
    if event.get('type') == 'message':
        transaction.on_commit(lambda: forget_badge(ids))
    realtime.notify_users(ids, event)


def _save_parts(msg, actor, parsed) -> None:
    """Mentions and record links of a message (again after an edit)."""
    msg.mentions.all().delete()
    conv = msg.conversation
    rows = []
    for uid in parsed.users:
        rows.append(Mention(message=msg, user_id=uid, kind='user'))
    if parsed.everyone:
        rows.append(Mention(message=msg, user=None, kind='channel'))
    if parsed.teams:
        from crm.models import UserProfile
        for uid in UserProfile.objects.filter(team_id__in=parsed.teams).values_list('user_id', flat=True):
            if uid not in parsed.users:
                rows.append(Mention(message=msg, user_id=uid, kind='team'))
    if parsed.bee:
        rows.append(Mention(message=msg, user=None, kind='bee'))
    Mention.objects.bulk_create(rows)
    msg.links.all().delete()
    for kind_key, oid, label in parsed.records[:10]:
        kind = registry.get_kind(kind_key)
        obj = kind.get(oid) if kind else None
        if actor is not None and (obj is None or not kind.can_view(actor, obj)):
            continue                     # you cannot share what you cannot open
        RecordLink.objects.get_or_create(message=msg, record_kind=kind_key, object_id=str(oid),
                                         defaults={'label': (label or kind.title(obj))[:200]})
    # Someone mentioned in a record's discussion who may open the record joins it, so they see the replies.
    if conv.kind == KIND_RECORD and parsed.users:
        kind, obj = record_of(conv)
        for u in User.objects.filter(pk__in=parsed.users):
            if is_chat_user(u) and kind and kind.can_view(u, obj):
                _join(conv, u)


def send(actor, conv, body: str, *, parent_id=None, files=(), voice=None, urgent=False, client_id='', meta=None) -> Message:
    body = (body or '').strip()
    if len(body) > MAX_BODY:
        raise ChatError(f'A message can be up to {MAX_BODY:,} characters. Split it or attach a file.')
    if not body and not files and not voice:
        raise ChatError('Write a message or attach a file.')
    if client_id:
        existing = Message.objects.filter(author=actor, client_id=client_id[:40]).first()
        if existing:
            return existing
    m = membership(actor, conv)
    thread_reply = bool(parent_id and conv.admins_only_posting and not conv.archived_at and can_open(actor, conv))
    if not can_post(actor, conv, m) and not thread_reply:
        if conv.admins_only_posting:
            raise ChatError('Only administrators post in this channel.')
        raise ChatError('You cannot post here.' + (' This channel is archived.' if conv.archived_at else ''))
    parent = None
    if parent_id:
        parent = Message.objects.filter(pk=parent_id, conversation=conv, parent__isnull=True).first()
        if parent is None:
            raise ChatError('The message you are replying to is gone.')
    from . import files as chatfiles
    stored = [chatfiles.prepare(f) for f in files][:10]
    voice_part = chatfiles.prepare_voice(*voice) if voice else None
    parsed = render.parse(body)
    with transaction.atomic():
        if m is None:
            m = _join(conv, actor)
        try:
            with transaction.atomic():
                # Urgent only where it is personal: a direct or group chat, a private channel, or a message that mentions people.
                is_urgent = bool(urgent) and (conv.kind != KIND_CHANNEL or bool(parsed.users))
                msg = _create_message(conv, actor, body, parent=parent, urgent=is_urgent, client_id=client_id, meta=meta)
        except IntegrityError:
            return Message.objects.get(author=actor, client_id=client_id[:40])
        _save_parts(msg, actor, parsed)
        for part in stored:
            chatfiles.attach(msg, part)
        if voice_part:
            chatfiles.attach(msg, voice_part)
        transaction.on_commit(lambda: alert(msg.pk))
        if parsed.bee and ChatSettings.get().bee_enabled:
            if permissions.has_perm(actor, 'business_desk', 'view'):
                transaction.on_commit(lambda: run_later('teamchat.bee.reply', msg.pk))
            else:
                transaction.on_commit(lambda: post_bee(conv, 'Only people with BEE access can ask me here. Ask an administrator.',
                                                       parent=parent or msg))
    return msg


def post_bee(conv, text: str, *, parent=None, meta=None) -> Message:
    with transaction.atomic():
        msg = _create_message(conv, None, text[:MAX_BODY], kind=MSG_BEE, parent=parent, meta=meta)
        _save_parts(msg, None, render.parse(msg.body))
        transaction.on_commit(lambda: alert(msg.pk))
    return msg


def post_auto(conv, text: str, *, meta=None) -> Message:
    with transaction.atomic():
        msg = _create_message(conv, None, text[:MAX_BODY], kind=MSG_AUTO, meta=meta)
        _save_parts(msg, None, render.parse(msg.body))
        transaction.on_commit(lambda: alert(msg.pk))
    return msg


def edit(actor, msg, body: str) -> Message:
    body = (body or '').strip()
    if msg.author_id != actor.pk or msg.kind != MSG_USER:
        raise ChatError('You can only edit your own messages.')
    if msg.deleted_at:
        raise ChatError('This message was deleted.')
    if not body and not msg.files.exists():
        raise ChatError('A message cannot be empty. Delete it instead.')
    if len(body) > MAX_BODY:
        raise ChatError(f'A message can be up to {MAX_BODY:,} characters.')
    if body == msg.body:
        return msg
    before = set(msg.mentions.filter(user__isnull=False).values_list('user_id', flat=True))
    with transaction.atomic():
        MessageEdit.objects.create(message=msg, body=msg.body, changed_by=actor, action='edit')
        msg.body, msg.edited_at = body, timezone.now()
        msg.save(update_fields=['body', 'edited_at'])
        _save_parts(msg, actor, render.parse(body))
        after = set(msg.mentions.filter(user__isnull=False).values_list('user_id', flat=True))
        if after - before:
            transaction.on_commit(lambda: alert(msg.pk, only=after - before))
    _tell_members(msg.conversation, {'type': 'changed', 'id': msg.conversation_id, 'message': msg.pk})
    return msg


def delete(actor, msg) -> None:
    own = msg.author_id == actor.pk
    if not own and not is_chat_admin(actor):
        raise ChatError('You can only delete your own messages.')
    if msg.deleted_at:
        return
    with transaction.atomic():
        MessageEdit.objects.create(message=msg, body=msg.body, changed_by=actor, action='delete')
        msg.deleted_at, msg.deleted_by = timezone.now(), actor
        msg.pinned_at = None
        msg.save(update_fields=['deleted_at', 'deleted_by', 'pinned_at'])
        if not own:
            audit.log('chat.message_deleted', actor=actor, object_type='teamchat.message', object_id=str(msg.pk),
                      object_repr=f'Message by {name_of(msg.author)}', reason='Removed by an administrator')
    _tell_members(msg.conversation, {'type': 'changed', 'id': msg.conversation_id, 'message': msg.pk})


def get_message(user, pk) -> Message:
    msg = Message.objects.select_related('conversation').filter(pk=pk).first()
    if msg is None or not can_open(user, msg.conversation):
        raise NotFound('This message does not exist or you cannot see it.')
    return msg


def _valid_emoji(e: str) -> bool:
    e = (e or '').strip()
    return 0 < len(e) <= 16 and not re.search(r'[A-Za-z0-9<>&"\'\s]', e)


def react(actor, msg, emoji: str) -> bool:
    """Add the reaction, or take it away if it is already there. Returns True when added."""
    if not _valid_emoji(emoji):
        raise ChatError('Pick an emoji.')
    if msg.deleted_at or msg.conversation.archived_at or not can_open(actor, msg.conversation):
        raise ChatError('You cannot react here.')
    with transaction.atomic():
        got = Reaction.objects.filter(message=msg, user=actor, emoji=emoji.strip())
        if got.exists():
            got.delete()
            added = False
        else:
            if Reaction.objects.filter(message=msg).values('emoji').distinct().count() >= 20:
                raise ChatError('This message has enough different reactions.')
            Reaction.objects.create(message=msg, user=actor, emoji=emoji.strip())
            added = True
    _tell_members(msg.conversation, {'type': 'changed', 'id': msg.conversation_id, 'message': msg.pk})
    return added


def pin(actor, msg, on=True) -> None:
    if not can_post(actor, msg.conversation) or msg.deleted_at:
        raise ChatError('You cannot pin messages here.')
    msg.pinned_at, msg.pinned_by = (timezone.now(), actor) if on else (None, None)
    msg.save(update_fields=['pinned_at', 'pinned_by'])
    if on:
        _note(msg.conversation, f'{name_of(actor)} pinned a message.', actor)
    _tell_members(msg.conversation, {'type': 'changed', 'id': msg.conversation_id, 'message': msg.pk})


def lead_of(msg):
    """The lead a message is about: the lead whose discussion it is in, or the first lead it links to."""
    from crm.models import Lead
    conv = msg.conversation
    if conv.kind == KIND_RECORD and conv.record_kind == 'lead':
        pk = conv.object_id
    else:
        pk = next((link.object_id for link in msg.links.all() if link.record_kind == 'lead'), None)
    return Lead.objects.filter(pk=pk).first() if pk and str(pk).isdigit() else None


def can_note_lead(actor, lead) -> bool:
    from crm.core import permissions
    from crm.modules.leads.views import lead_scope_extra
    return bool(lead and permissions.has_perm(actor, 'leads', 'edit')
                and permissions.in_scope(actor, 'leads', 'edit', lead, extra_q=lead_scope_extra(actor)))


def note_to_lead(actor, msg):
    """Keep a chat message on the lead's own history as a note, so a decision made in chat is not lost in the scroll."""
    from crm.modules.leads import services as leads
    if msg.deleted_at or msg.kind not in (MSG_USER, MSG_BEE) or not can_open(actor, msg.conversation):
        raise NotFound('This message is not available.')
    lead = lead_of(msg)
    if not can_note_lead(actor, lead):
        raise ChatError('There is no lead here that you may add notes to.')
    who = name_of(msg.author) if msg.author else 'BEE'
    text = render.plain(msg.body).strip() or ('(a file)' if msg.files.exists() else '')
    summary = f'From Team Chat, {who} on {timezone.localtime(msg.created_at):%d %b %Y %H:%M}: {text}'[:2000]
    activity = leads.log_activity(lead, kind='note', summary=summary, actor=actor)
    from crm.core import audit
    audit.log('chat.note_to_lead', lead, actor=actor, changes={'message': msg.pk})
    return activity


def save_item(actor, msg, *, on=True, remind_at=None) -> SavedItem | None:
    if not on:
        SavedItem.objects.filter(user=actor, message=msg).delete()
        return None
    if remind_at is not None and remind_at <= timezone.now():
        raise ChatError('Choose a time in the future for the reminder.')
    item, _ = SavedItem.objects.get_or_create(user=actor, message=msg)
    if remind_at is not None:
        item.remind_at, item.reminded_at, item.done_at = remind_at, None, None
        item.save(update_fields=['remind_at', 'reminded_at', 'done_at'])
    return item


def forward(actor, msg, target, note: str = '') -> Message:
    if msg.deleted_at:
        raise ChatError('This message was deleted.')
    who = name_of(msg.author) if msg.author else ('BEE' if msg.kind == MSG_BEE else 'Team Chat')
    quoted = '\n'.join('> ' + line for line in (msg.body or '(attachment)').splitlines()[:20])
    body = (note.strip() + '\n' if note.strip() else '') + f'> **{who}** wrote:\n{quoted}'
    return send(actor, target, body[:MAX_BODY], meta={'forwarded_from': msg.pk})


# ---------------------------------------------------------------- polls

def create_poll(actor, conv, question: str, options, *, multiple=False, anonymous=False) -> Message:
    question = (question or '').strip()
    opts = [o.strip()[:100] for o in options if o and o.strip()]
    if not question:
        raise ChatError('Write the question.')
    if not 2 <= len(opts) <= 10 or len(set(opts)) != len(opts):
        raise ChatError('Give between 2 and 10 different answers.')
    if not can_post(actor, conv):
        raise ChatError('You cannot post here.')
    with transaction.atomic():
        if membership(actor, conv) is None:
            _join(conv, actor)
        msg = _create_message(conv, actor, f'📊 {question}', kind=MSG_POLL)
        Poll.objects.create(message=msg, question=question[:200], options=opts, multiple=multiple, anonymous=anonymous)
        transaction.on_commit(lambda: alert(msg.pk))
    return msg


def vote(actor, poll, choices) -> None:
    if poll.closed_at:
        raise ChatError('This poll is closed.')
    if not can_open(actor, poll.message.conversation):
        raise ChatError('You cannot vote here.')
    picks = sorted({int(c) for c in choices if str(c).isdigit() and 0 <= int(c) < len(poll.options)})
    if not poll.multiple:
        picks = picks[:1]
    with transaction.atomic():
        PollVote.objects.filter(poll=poll, user=actor).delete()
        PollVote.objects.bulk_create([PollVote(poll=poll, user=actor, option=c) for c in picks])
    _tell_members(poll.message.conversation, {'type': 'changed', 'id': poll.message.conversation_id, 'message': poll.message_id})


def close_poll(actor, poll) -> None:
    if poll.message.author_id != actor.pk and not is_chat_admin(actor):
        raise ChatError('Only the person who asked can close this poll.')
    poll.closed_at = timezone.now()
    poll.save(update_fields=['closed_at'])
    _tell_members(poll.message.conversation, {'type': 'changed', 'id': poll.message.conversation_id, 'message': poll.message_id})


# ---------------------------------------------------------------- scheduled messages

def schedule(actor, conv, body: str, send_at, parent_id=None) -> ScheduledMessage:
    body = (body or '').strip()
    if not body:
        raise ChatError('Write the message to send later.')
    if len(body) > MAX_BODY:
        raise ChatError(f'A message can be up to {MAX_BODY:,} characters.')
    if send_at <= timezone.now() + timedelta(minutes=1):
        raise ChatError('Choose a time at least a minute from now.')
    if send_at > timezone.now() + timedelta(days=120):
        raise ChatError('Messages can be scheduled up to 120 days ahead.')
    if not can_post(actor, conv):
        raise ChatError('You cannot post here.')
    parent = Message.objects.filter(pk=parent_id, conversation=conv).first() if parent_id else None
    return ScheduledMessage.objects.create(conversation=conv, author=actor, body=body, parent=parent, send_at=send_at)


def send_due(now=None) -> int:
    now = now or timezone.now()
    sent = 0
    for item in ScheduledMessage.objects.filter(send_at__lte=now, sent_message__isnull=True, cancelled_at__isnull=True,
                                                error='').select_related('conversation', 'author')[:200]:
        try:
            msg = send(item.author, item.conversation, item.body, parent_id=item.parent_id, client_id=f'sched-{item.pk}')
            item.sent_message = msg
            item.save(update_fields=['sent_message'])
            sent += 1
        except ChatError as exc:
            item.error = str(exc)[:200]
            item.save(update_fields=['error'])
    return sent


# ---------------------------------------------------------------- alerts

def _in_quiet_hours(now=None) -> bool:
    s = ChatSettings.get()
    t = timezone.localtime(now or timezone.now()).time()
    start, end = s.quiet_start, s.quiet_end
    if isinstance(start, str):
        from datetime import time as _t
        start, end = _t.fromisoformat(start), _t.fromisoformat(end)
    return (start <= t or t < end) if start > end else (start <= t < end)


def conversation_title(conv, viewer) -> str:
    if conv.kind == KIND_DIRECT:
        other = conv.memberships.exclude(user=viewer).select_related('user').first()
        return name_of(other.user) if other else f'{name_of(viewer)} (you)'
    if conv.kind == KIND_GROUP:
        names = [name_of(m.user).split()[0] for m in conv.memberships.filter(left_at__isnull=True).exclude(user=viewer).select_related('user')[:4]]
        return ', '.join(names) or 'Group chat'
    if conv.kind == KIND_RECORD:
        kind, obj = record_of(conv)
        return kind.title(obj) if (kind and obj is not None) else conv.name or 'Record discussion'
    return f'#{conv.name}'


def message_url(msg) -> str:
    base = f'/crm/chat/c/{msg.conversation_id}/'
    return f'{base}?m={msg.parent_id or msg.pk}' + (f'&r={msg.pk}' if msg.parent_id else '')


def alert(message_id: int, only=None) -> int:
    """Inbox alerts and phone notifications for one new message. Returns the number of people alerted.

    Who: everyone in a direct or group chat; people mentioned (or @everyone); people in the thread being replied to; and
    anyone who asked for every message. Muted conversations stay silent. Nobody is buzzed for a conversation they have open
    on screen. Between quiet hours only urgent messages reach phones; the Inbox still gets them."""
    from crm.core.notify import send_push
    from crm.models import Notification
    msg = Message.objects.select_related('conversation', 'author', 'parent').filter(pk=message_id).first()
    if msg is None or msg.deleted_at:
        return 0
    conv = msg.conversation
    mentioned = set(msg.mentions.filter(user__isnull=False).values_list('user_id', flat=True))
    everyone = msg.mentions.filter(kind='channel').exists()
    thread_people = set()
    if msg.parent_id:
        thread_people = set(Message.objects.filter(parent_id=msg.parent_id).values_list('author_id', flat=True)) | {msg.parent.author_id}
    members = {m.user_id: m for m in conv.memberships.filter(left_at__isnull=True).select_related('user', 'user__crm_profile')}
    # Mentioned people who may read the conversation but are not in it (a public channel) still hear about it.
    for uid in mentioned - set(members):
        u = User.objects.filter(pk=uid).first()
        if u and can_open(u, conv):
            members[uid] = Membership(conversation=conv, user=u, notify=NOTIFY_MENTIONS, last_read_id=0, alerted_upto=0)
    quiet = _in_quiet_hours() and not msg.urgent
    who = name_of(msg.author) if msg.author else ('BEE' if msg.kind == MSG_BEE else 'Team Chat')
    text = render.plain(msg.body)[:300] or ('Sent a file' if msg.files.exists() else '')
    url = message_url(msg)
    count = 0
    for uid, m in members.items():
        if uid == msg.author_id or (only is not None and uid not in only):
            continue
        u = m.user
        if not is_chat_user(u) or m.notify == NOTIFY_NONE:
            continue
        direct = conv.kind in (KIND_DIRECT, KIND_GROUP)
        is_mention = uid in mentioned or everyone
        in_thread = uid in thread_people
        if not (direct or is_mention or in_thread or m.notify == NOTIFY_ALL):
            continue
        if realtime.is_watching(uid, conv.pk):
            continue
        place = conversation_title(conv, u)
        if is_mention:
            title = f'{who} mentioned you' + ('' if conv.kind == KIND_DIRECT else f' in {place}')
        elif in_thread and msg.parent_id:
            title = f'{who} replied in a thread' + ('' if conv.kind == KIND_DIRECT else f' in {place}')
        elif conv.kind == KIND_DIRECT:
            title = who
        else:
            title = f'{who} in {place}'
        title = title[:200]
        # One Inbox alert per conversation until it is read; later messages only buzz the phone.
        first = m.pk is None or m.alerted_upto <= m.last_read_id or is_mention
        if first:
            try:
                with transaction.atomic():
                    Notification.objects.create(user=u, title=title, body=text[:500], url=url[:300], event_type='chat',
                                                level='warning' if msg.urgent else 'info',
                                                dedupe_key=f'chat:{msg.pk}')
            except IntegrityError:
                pass
            if m.pk:
                Membership.objects.filter(pk=m.pk).update(alerted_upto=msg.pk)
        profile = getattr(u, 'crm_profile', None)
        if not quiet and (profile is None or profile.notify_push):
            send_push(u, title, body=text, url=url, tag='chat')
        realtime.notify_users([uid], {'type': 'alert', 'id': conv.pk, 'message': msg.pk, 'title': title, 'body': text[:140], 'url': url})
        count += 1
    return count


# ---------------------------------------------------------------- reading lists

def unread_q(user):
    """Annotations for a membership queryset: unread messages and unread mentions."""
    base = Message.objects.filter(conversation=OuterRef('conversation'), id__gt=OuterRef('last_read_id'), parent__isnull=True,
                                  deleted_at__isnull=True).exclude(author=user).exclude(kind=MSG_SYSTEM)
    unread = Subquery(base.values('conversation').annotate(c=Count('id')).values('c')[:1])
    mentions = Subquery(base.filter(Q(mentions__user=user) | Q(mentions__kind='channel')).values('conversation')
                        .annotate(c=Count('id', distinct=True)).values('c')[:1])
    return {'unread': Coalesce(unread, 0), 'unread_mentions': Coalesce(mentions, 0)}


def badge_count(user) -> int:
    """The number on the Chat tab: conversations with something for this person (direct messages, mentions, or channels
    they follow closely). Cached for a few seconds so every page load stays light."""
    from django.core.cache import cache
    if not is_chat_user(user):
        return 0
    key = f'tc:badge:{user.pk}'
    got = cache.get(key)
    if got is not None:
        return got
    rows = (Membership.objects.filter(user=user, left_at__isnull=True, conversation__last_message_id__gt=F('last_read_id'))
            .exclude(notify=NOTIFY_NONE).annotate(**unread_q(user)).values('conversation__kind', 'notify', 'unread', 'unread_mentions'))
    n = sum(1 for r in rows if r['unread'] and (r['conversation__kind'] in (KIND_DIRECT, KIND_GROUP) or r['unread_mentions']
                                                  or r['notify'] == NOTIFY_ALL))
    cache.set(key, n, 10)
    return n


def forget_badge(user_ids) -> None:
    from django.core.cache import cache
    cache.delete_many([f'tc:badge:{u}' for u in user_ids])


def search(user, term: str, *, conversation=None, author=None, has_file=False, after=None, before=None, limit=40):
    term = (term or '').strip()
    open_ids = set(Membership.objects.filter(user=user, left_at__isnull=True).values_list('conversation_id', flat=True))
    open_ids |= set(Conversation.objects.filter(kind=KIND_CHANNEL).values_list('id', flat=True))
    qs = Message.objects.filter(conversation_id__in=open_ids, deleted_at__isnull=True, purged_at__isnull=True) \
        .exclude(kind=MSG_SYSTEM).select_related('conversation', 'author')
    if conversation is not None:
        qs = qs.filter(conversation=conversation)
    if author is not None:
        qs = qs.filter(author=author)
    if has_file:
        qs = qs.filter(files__isnull=False).distinct()
    if after:
        qs = qs.filter(created_at__date__gte=after)
    if before:
        qs = qs.filter(created_at__date__lte=before)
    if term:
        from django.db import connection
        if connection.vendor == 'postgresql':
            from django.contrib.postgres.search import SearchQuery, SearchVector
            qs = qs.annotate(_sv=SearchVector('body', config='simple')).filter(
                Q(_sv=SearchQuery(term, config='simple', search_type='websearch')) | Q(body__icontains=term))
        else:
            for word in term.split()[:6]:
                qs = qs.filter(body__icontains=word)
    elif not (author or has_file or conversation):
        return []
    # Record discussions are only searchable while the person may still open the record.
    out = []
    checked = {}
    for msg in qs.order_by('-id')[:limit * 2]:
        c = msg.conversation
        if c.kind == KIND_RECORD:
            if c.pk not in checked:
                checked[c.pk] = can_open(user, c)
            if not checked[c.pk]:
                continue
        out.append(msg)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- presence

def status_of(users) -> dict:
    """online / away from open windows; "On leave" or "Not checked in" from attendance today."""
    from crm.core import india
    from crm.models import Attendance, Employee, LeaveRequest
    ids = [u.pk if hasattr(u, 'pk') else u for u in users]
    live = realtime.presence_of(ids)
    today = india.today()
    emp = dict(Employee.objects.filter(user_id__in=ids).values_list('user_id', 'pk'))
    on_leave = set(LeaveRequest.objects.filter(employee_id__in=emp.values(), status='approved', start_date__lte=today,
                                               end_date__gte=today).values_list('employee_id', flat=True))
    att = dict(Attendance.objects.filter(employee_id__in=emp.values(), att_date=today).values_list('employee_id', 'status'))
    checked_in = set(Attendance.objects.filter(employee_id__in=emp.values(), att_date=today, check_in__isnull=False)
                     .values_list('employee_id', flat=True))
    out = {}
    for uid in ids:
        e = emp.get(uid)
        note = ''
        if e and (e in on_leave or att.get(e) == 'leave'):
            note = 'On leave'
        elif e and att.get(e) == 'wfh':
            note = 'Working from home'
        elif e and e not in checked_in and att.get(e) not in ('present', 'half_day', 'wfh'):
            note = 'Not checked in'
        out[uid] = {'state': live.get(uid, 'offline'), 'note': note}
    return out


# ---------------------------------------------------------------- background work

def run_later(path: str, *args) -> None:
    """Run slow work (BEE replies) off the request: Celery when it is set up, a thread otherwise, in line during tests."""
    from importlib import import_module
    module_path, func = path.rsplit('.', 1)
    if getattr(settings, 'TEAMCHAT_SYNC_TASKS', False):
        getattr(import_module(module_path), func)(*args)
        return
    if getattr(settings, 'CELERY_BROKER_URL', ''):
        try:
            from .tasks import run_job
            run_job.delay(path, list(args))
            return
        except Exception:
            logger.warning('Celery unavailable, running %s in a thread', path)

    def go():
        from django.db import connection
        try:
            getattr(import_module(module_path), func)(*args)
        except Exception:
            logger.exception('Team Chat background job %s failed', path)
        finally:
            connection.close()
    threading.Thread(target=go, daemon=True, name=f'teamchat-{func}').start()


# ---------------------------------------------------------------- scheduled jobs (run from the CRM's job runner)

def remind_due(now=None) -> int:
    from crm.models import Notification
    from crm.core.notify import send_push
    now = now or timezone.now()
    n = 0
    for item in SavedItem.objects.filter(remind_at__lte=now, reminded_at__isnull=True).select_related('message', 'user')[:200]:
        msg = item.message
        text = render.plain(msg.body)[:300] or 'A message you saved'
        try:
            with transaction.atomic():
                Notification.objects.create(user=item.user, title='Reminder from Team Chat', body=text, url=message_url(msg),
                                            event_type='chat', level='warning', dedupe_key=f'chat-remind:{item.pk}:{item.remind_at:%Y%m%d%H%M}')
        except IntegrityError:
            pass
        send_push(item.user, 'Reminder from Team Chat', body=text, url=message_url(msg), tag='chat')
        item.reminded_at = now
        item.save(update_fields=['reminded_at'])
        n += 1
    return n


def daily_digest(now=None) -> int:
    """An email to each person with direct messages and mentions they have not read for over 4 hours."""
    from crm.core.notify import send_email
    s = ChatSettings.get()
    if not s.digest_enabled:
        return 0
    now = now or timezone.now()
    cutoff = now - timedelta(hours=4)
    sent = 0
    for user in chat_users().select_related('crm_profile'):
        profile = getattr(user, 'crm_profile', None)
        if not user.email or (profile is not None and not profile.notify_email):
            continue
        lines = []
        for m in Membership.objects.filter(user=user, left_at__isnull=True).exclude(notify=NOTIFY_NONE).select_related('conversation'):
            conv = m.conversation
            pending = Message.objects.filter(conversation=conv, id__gt=m.last_read_id, created_at__lt=cutoff,
                                             deleted_at__isnull=True).exclude(author=user).exclude(kind=MSG_SYSTEM)
            if conv.kind not in (KIND_DIRECT, KIND_GROUP):
                pending = pending.filter(Q(mentions__user=user) | Q(mentions__kind='channel')).distinct()
            items = list(pending.select_related('author').order_by('-id')[:3])
            if not items:
                continue
            lines.append(f'{conversation_title(conv, user)}:')
            for msg in reversed(items):
                lines.append(f'  - {name_of(msg.author) if msg.author else "BEE"}: {render.plain(msg.body)[:160]}')
        if lines:
            base = (settings.SITE_BASE_URL or '').rstrip('/')
            send_email(user.email, 'Team Chat: messages waiting for you',
                       'You have unread messages in Team Chat:\n\n' + '\n'.join(lines) + f'\n\nOpen Team Chat: {base}/crm/chat/',
                       template_code='teamchat:digest')
            sent += 1
    return sent


def apply_retention(now=None) -> int:
    """Hide the text of messages older than the company's retention period (if one is set). Pinned messages stay."""
    s = ChatSettings.get()
    if not s.retention_days:
        return 0
    now = now or timezone.now()
    old = Message.objects.filter(created_at__lt=now - timedelta(days=s.retention_days), purged_at__isnull=True,
                                 pinned_at__isnull=True).exclude(kind=MSG_SYSTEM)[:2000]
    n = 0
    for msg in old:
        with transaction.atomic():
            msg.body, msg.purged_at = '', now
            msg.save(update_fields=['body', 'purged_at'])
            msg.links.all().delete()
            n += 1
    return n


def export(actor, conv, reason: str) -> str:
    """The whole conversation as CSV, for a legal or HR reason. Only the business owner; always written to the audit log."""
    if not permissions.is_super_admin(actor):
        raise ChatError('Only the business owner can export a conversation.')
    reason = (reason or '').strip()
    if len(reason) < 10:
        raise ChatError('Write why this conversation is being exported (at least 10 characters).')
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(['Sent (India time)', 'From', 'Thread reply to', 'Message', 'Files', 'Edited', 'Deleted'])
    for msg in conv.messages.select_related('author').prefetch_related('files', 'edits').order_by('id'):
        body = msg.body
        if msg.deleted_at:
            last = [e for e in msg.edits.all() if e.action == 'delete']
            body = last[-1].body if last else body
        w.writerow([timezone.localtime(msg.created_at).strftime('%Y-%m-%d %H:%M'),
                    name_of(msg.author) if msg.author else msg.get_kind_display(), msg.parent_id or '',
                    render.plain(body, hide_records=False), '; '.join(f.original_name for f in msg.files.all()),
                    'yes' if msg.edited_at else '', 'yes' if msg.deleted_at else ''])
    audit.log('chat.exported', actor=actor, object_type='teamchat.conversation', object_id=str(conv.pk),
              object_repr=conversation_title(conv, actor), reason=reason[:300])
    return out.getvalue()
