"""The live connection for one open chat window.

The window only listens: new messages are sent over normal HTTP (so they are checked, rate-limited and never lost), and
the server pushes small "something changed" events here. The window does send three small things: that the person is
typing, that they are still here (or away), and which conversation they are looking at (so their phone is not buzzed
for it).
"""
from __future__ import annotations

import json

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer

from . import realtime


class ChatConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        user = self.scope.get('user')
        if user is None or not user.is_authenticated or not await self._allowed(user):
            await self.close(code=4401)
            return
        self.user_id = user.pk
        self.group = realtime.group_for(user.pk)
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()
        await database_sync_to_async(realtime.mark_online)(user.pk)
        await self._tell_presence('online')

    async def disconnect(self, code):
        if getattr(self, 'group', None):
            await self.channel_layer.group_discard(self.group, self.channel_name)
            await database_sync_to_async(realtime.mark_offline)(self.user_id)
            await self._tell_presence('offline')

    async def receive(self, text_data=None, bytes_data=None):
        if not getattr(self, 'group', None) or not text_data or len(text_data) > 2000:
            return
        try:
            data = json.loads(text_data)
        except ValueError:
            return
        kind = data.get('type')
        if kind == 'ping':
            state = 'away' if data.get('state') == 'away' else 'online'
            await database_sync_to_async(realtime.mark_online)(self.user_id, state)
            focus = data.get('focus')
            await database_sync_to_async(realtime.set_focus)(self.user_id, int(focus) if str(focus).isdigit() else None)
            if data.get('changed'):
                await self._tell_presence(state)
            await self.send(text_data=json.dumps({'type': 'pong'}))
        elif kind == 'typing' and str(data.get('conversation', '')).isdigit():
            await database_sync_to_async(self._typing)(int(data['conversation']), data.get('parent'))

    async def tc_event(self, event):
        await self.send(text_data=json.dumps(event['event']))

    @database_sync_to_async
    def _allowed(self, user):
        from .services import is_chat_user
        return is_chat_user(user)

    def _typing(self, conversation_id, parent):
        from . import serialize
        from .models import Conversation
        from .services import can_open
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.filter(pk=self.user_id).first()
        conv = Conversation.objects.filter(pk=conversation_id).first()
        if user is None or conv is None or not can_open(user, conv):
            return
        others = [u for u in conv.memberships.filter(left_at__isnull=True).values_list('user_id', flat=True) if u != self.user_id]
        realtime._send(others, {'type': 'typing', 'id': conv.pk, 'user': serialize.person(user),
                                'parent': parent if str(parent or '').isdigit() else None})

    async def _tell_presence(self, state):
        await database_sync_to_async(self._presence)(state)

    def _presence(self, state):
        from .models import Membership
        from .models import KIND_DIRECT
        convs = Membership.objects.filter(user_id=self.user_id, left_at__isnull=True, conversation__kind=KIND_DIRECT) \
            .values_list('conversation_id', flat=True)
        others = set(Membership.objects.filter(conversation_id__in=list(convs), left_at__isnull=True)
                     .exclude(user_id=self.user_id).values_list('user_id', flat=True))
        realtime._send(others, {'type': 'presence', 'user': self.user_id, 'state': state})
