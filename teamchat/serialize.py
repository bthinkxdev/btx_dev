"""What the chat page receives: conversations and messages as JSON, worked out for one viewer.

Record cards and chips are decided per viewer (the same message can show an invoice to the accountant and only
"an invoice" to a designer), so nothing here is cached across people.
"""
from __future__ import annotations

from collections import defaultdict

from django.db.models import Prefetch
from django.urls import reverse

from . import registry, render
from .models import (KIND_DIRECT, KIND_GROUP, KIND_RECORD, MSG_BEE, MSG_SYSTEM, MSG_USER, Membership, Message, PollVote,
                     SavedItem)
from .services import (can_manage, can_post, conversation_title, initials, is_chat_admin, name_of, status_of,
                       unread_q)

COLORS = ['#2563eb', '#7c3aed', '#db2777', '#ea580c', '#16a34a', '#0891b2', '#ca8a04', '#4f46e5', '#dc2626', '#0d9488']


def person(u) -> dict | None:
    if u is None:
        return None
    return {'id': u.pk, 'name': name_of(u), 'short': name_of(u).split()[0], 'initials': initials(u), 'color': COLORS[u.pk % len(COLORS)]}


def _iso(dt):
    return dt.isoformat() if dt else None


class Viewer:
    """Remembers, for one request, which records this person may open (many messages share the same cards)."""

    def __init__(self, user):
        self.user = user
        self._can = {}

    def allowed(self, kind_key, oid):
        key = (kind_key, str(oid))
        if key not in self._can:
            kind = registry.get_kind(kind_key)
            obj = kind.get(oid) if kind else None
            ok = bool(kind and kind.can_view(self.user, obj))
            self._can[key] = (ok, kind.url(obj) if ok else '')
        return self._can[key]


def conversation_json(conv, m: Membership | None, user, *, presence=None, full=False) -> dict:
    out = {
        'id': conv.pk, 'kind': conv.kind, 'title': conversation_title(conv, user), 'name': conv.name, 'topic': conv.topic,
        'url': reverse('teamchat:chat_conversation', args=[conv.pk]),
        'archived': bool(conv.archived_at), 'is_default': conv.is_default, 'team': bool(conv.team_id),
        'admins_only': conv.admins_only_posting, 'last_at': _iso(conv.last_message_at), 'last_id': conv.last_message_id,
        'member': m is not None, 'starred': bool(m and m.starred), 'notify': m.notify if m else 'mentions',
        'last_read': m.last_read_id if m else conv.last_message_id,
        'unread': getattr(m, 'unread', 0) if m else 0, 'mentions': getattr(m, 'unread_mentions', 0) if m else 0,
    }
    if conv.kind == KIND_DIRECT:
        other = next((x for x in conv.memberships.all() if x.user_id != user.pk), None)
        if other:
            out['person'] = person(other.user)
            if presence is not None:
                out['presence'] = presence.get(other.user_id, {'state': 'offline', 'note': ''})
        else:
            out['person'] = person(user)
            out['self'] = True
    if conv.kind == KIND_RECORD:
        out['record'] = registry.card(conv.record_kind, conv.object_id, user)
    if full:
        members = [x for x in conv.memberships.all() if x.left_at is None]
        out.update({
            'description': conv.description, 'auto_posts': conv.auto_posts,
            'can_post': can_post(user, conv, m), 'can_reply': bool(not conv.archived_at and (can_post(user, conv, m) or conv.admins_only_posting)), 'can_manage': can_manage(user, conv), 'is_admin': is_chat_admin(user),
            'member_count': len(members), 'members': [{**person(x.user), 'owner': x.is_owner} for x in members[:60]],
            'pinned': Message.objects.filter(conversation=conv, pinned_at__isnull=False, deleted_at__isnull=True).count(),
        })
        if conv.kind in (KIND_DIRECT, KIND_GROUP):
            out['seen'] = {x.user_id: x.last_read_id for x in members if x.user_id != user.pk}
    return out


def sidebar(user) -> list[dict]:
    rows = (Membership.objects.filter(user=user, left_at__isnull=True, hidden=False)
            .select_related('conversation').annotate(**unread_q(user))
            .prefetch_related(Prefetch('conversation__memberships', queryset=Membership.objects.filter(left_at__isnull=True)
                                       .select_related('user'))))
    others = set()
    for m in rows:
        if m.conversation.kind == KIND_DIRECT:
            others |= {x.user_id for x in m.conversation.memberships.all() if x.user_id != user.pk}
    presence = status_of(others) if others else {}
    out = [conversation_json(m.conversation, m, user, presence=presence) for m in rows
           if not (m.conversation.archived_at and m.conversation.kind != KIND_DIRECT)]
    out.sort(key=lambda c: c['last_at'] or '', reverse=True)
    return out


def _messages_qs():
    return (Message.objects.select_related('author', 'conversation', 'pinned_by')
            .prefetch_related('files', 'reactions__user', 'links', 'poll'))


def messages_json(msgs, user, *, viewer=None) -> list[dict]:
    viewer = viewer or Viewer(user)
    ids = [m.pk for m in msgs]
    saved = set(SavedItem.objects.filter(user=user, message_id__in=ids).values_list('message_id', flat=True))
    reminders = dict(SavedItem.objects.filter(user=user, message_id__in=ids, remind_at__isnull=False, reminded_at__isnull=True)
                     .values_list('message_id', 'remind_at'))
    votes = defaultdict(list)
    poll_ids = [m.poll.pk for m in msgs if hasattr(m, 'poll') and _has_poll(m)]
    for v in PollVote.objects.filter(poll_id__in=poll_ids).select_related('user'):
        votes[v.poll_id].append(v)
    reply_people = defaultdict(list)
    roots = [m.pk for m in msgs if m.reply_count]
    if roots:
        for pid, author in Message.objects.filter(parent_id__in=roots).select_related('author').values_list('parent_id', 'author'):
            if author and author not in reply_people[pid]:
                reply_people[pid].append(author)
    notable = _notable_leads(msgs, user)
    out = [_message(m, user, viewer, m.pk in saved, reminders.get(m.pk), votes, reply_people) for m in msgs]
    for m, row in zip(msgs, out):
        row['can_note'] = not row['deleted'] and m.kind in (MSG_USER, MSG_BEE) and _lead_id(m) in notable
    return out


def _lead_id(m):
    conv = m.conversation
    if conv.kind == KIND_RECORD and conv.record_kind == 'lead':
        return conv.object_id
    return next((link.object_id for link in m.links.all() if link.record_kind == 'lead'), None)


def _notable_leads(msgs, user) -> set:
    """Leads among these messages that this person may add notes to (checked once per lead)."""
    from crm.core import permissions
    from crm.models import Lead
    if not permissions.has_perm(user, 'leads', 'edit'):
        return set()
    ids = {i for i in (_lead_id(m) for m in msgs) if i and str(i).isdigit()}
    from .services import can_note_lead
    return {str(lead.pk) for lead in Lead.objects.filter(pk__in=ids) if can_note_lead(user, lead)}


def _has_poll(m) -> bool:
    try:
        return m.poll is not None
    except Exception:
        return False


def _message(m, user, viewer, saved, remind_at, votes, reply_people) -> dict:
    gone = bool(m.deleted_at)
    purged = bool(m.purged_at)
    out = {
        'id': m.pk, 'conversation': m.conversation_id, 'kind': m.kind, 'parent': m.parent_id,
        'author': person(m.author), 'bee': m.kind == MSG_BEE, 'created_at': _iso(m.created_at),
        'edited': bool(m.edited_at), 'deleted': gone, 'purged': purged, 'urgent': m.urgent,
        'pinned': bool(m.pinned_at), 'pinned_by': name_of(m.pinned_by) if m.pinned_by else '',
        'reply_count': m.reply_count, 'last_reply_at': _iso(m.last_reply_at),
        'repliers': [person(u) for u in _users(reply_people.get(m.pk, []))][:4],
        'saved': saved, 'remind_at': _iso(remind_at),
        'mine': m.author_id == user.pk,
        'can_edit': m.author_id == user.pk and m.kind == MSG_USER and not gone,
        'can_delete': (m.author_id == user.pk or is_chat_admin(user)) and not gone and m.kind != MSG_SYSTEM,
        'forwarded': bool(m.meta.get('forwarded_from')),
    }
    if gone:
        out.update(html='', text='', files=[], reactions=[], cards=[])
        return out
    if purged:
        out.update(html='<em>This message is past the company’s keep period and its text was removed.</em>', text='', files=[],
                   reactions=[], cards=[])
        return out
    out['html'] = render.to_html(m.body, viewer.allowed)
    out['text'] = m.body if m.author_id == user.pk else ''
    out['files'] = [{
        'id': f.pk, 'kind': f.kind, 'name': f.original_name, 'size': f.size, 'mime': f.mime_type, 'seconds': f.seconds,
        'width': f.width, 'height': f.height,
        'url': reverse('teamchat:chat_file', args=[f.pk]),
        'download': reverse('teamchat:chat_file', args=[f.pk]) + '?download=1',
        'thumb': reverse('teamchat:chat_file', args=[f.pk]) + '?v=thumb' if f.thumb_key else '',
        'view': reverse('teamchat:chat_file', args=[f.pk]) + ('?v=preview' if f.preview_key else ''),
    } for f in m.files.all()]
    groups = {}
    for r in m.reactions.all():
        g = groups.setdefault(r.emoji, {'emoji': r.emoji, 'count': 0, 'mine': False, 'names': []})
        g['count'] += 1
        g['mine'] = g['mine'] or r.user_id == user.pk
        if len(g['names']) < 10:
            g['names'].append(name_of(r.user))
    out['reactions'] = list(groups.values())
    out['cards'] = [registry.card(link.record_kind, link.object_id, user) for link in m.links.all()]
    if _has_poll(m):
        p = m.poll
        vs = votes.get(p.pk, [])
        counts = [0] * len(p.options)
        voters = [[] for _ in p.options]
        mine = set()
        for v in vs:
            if v.option < len(counts):
                counts[v.option] += 1
                if not p.anonymous:
                    voters[v.option].append(name_of(v.user))
                if v.user_id == user.pk:
                    mine.add(v.option)
        out['poll'] = {'id': p.pk, 'question': p.question, 'multiple': p.multiple, 'anonymous': p.anonymous,
                       'closed': bool(p.closed_at), 'total': len({v.user_id for v in vs}),
                       'options': [{'text': t, 'count': counts[i], 'mine': i in mine, 'voters': voters[i][:12]}
                                   for i, t in enumerate(p.options)],
                       'can_close': (m.author_id == user.pk or is_chat_admin(user)) and not p.closed_at}
    return out


def _users(ids):
    from django.contrib.auth import get_user_model
    if not ids:
        return []
    found = {u.pk: u for u in get_user_model().objects.filter(pk__in=ids)}
    return [found[i] for i in ids if i in found]


def page(conv, user, *, before=None, after=None, around=None, parent=None, limit=50):
    """A page of messages, oldest first. `around` opens a conversation at one message (a link from an alert or search)."""
    qs = _messages_qs().filter(conversation=conv)
    qs = qs.filter(parent_id=parent) if parent else qs.filter(parent__isnull=True)
    if around:
        older = list(qs.filter(id__lte=around).order_by('-id')[:limit // 2])
        newer = list(qs.filter(id__gt=around).order_by('id')[:limit // 2])
        msgs = list(reversed(older)) + newer
        more_before = qs.filter(id__lt=msgs[0].pk).exists() if msgs else False
        more_after = qs.filter(id__gt=msgs[-1].pk).exists() if msgs else False
    elif after is not None:
        msgs = list(qs.filter(id__gt=after).order_by('id')[:limit])
        more_before, more_after = False, len(msgs) == limit
    else:
        if before:
            qs = qs.filter(id__lt=before)
        msgs = list(reversed(list(qs.order_by('-id')[:limit])))
        more_before, more_after = (qs.filter(id__lt=msgs[0].pk).exists() if msgs else False), False
    return {'messages': messages_json(msgs, user), 'more_before': more_before, 'more_after': more_after}


def search_json(msgs, user) -> list[dict]:
    viewer = Viewer(user)
    out = []
    for m in msgs:
        out.append({'id': m.pk, 'conversation': m.conversation_id, 'parent': m.parent_id, 'where': conversation_title(m.conversation, user),
                    'author': person(m.author), 'bee': m.kind == MSG_BEE, 'created_at': _iso(m.created_at),
                    'html': render.to_html(m.body, viewer.allowed),
                    'url': f'/crm/chat/c/{m.conversation_id}/?m={m.parent_id or m.pk}' + (f'&r={m.pk}' if m.parent_id else '')})
    return out


def file_json(f, user) -> dict:
    return {'id': f.pk, 'kind': f.kind, 'name': f.original_name, 'size': f.size, 'mime': f.mime_type,
            'url': reverse('teamchat:chat_file', args=[f.pk]), 'thumb': reverse('teamchat:chat_file', args=[f.pk]) + '?v=thumb' if f.thumb_key else '',
            'download': reverse('teamchat:chat_file', args=[f.pk]) + '?download=1', 'message': f.message_id,
            'author': person(f.message.author), 'created_at': _iso(f.created_at)}
