"""Live delivery: tell people's open chat windows that something changed, and keep track of who is online.

Each person's windows listen on their own group ("tc.u.<id>"). The server decides who hears about what, so nothing is
ever sent to someone outside the conversation. Events are small ("message 812 in conversation 4 changed"); the page then
asks for the message itself, which goes through the normal permission checks (record cards differ per person).

If the live connection is down (no Redis locally, a phone that dropped the socket), the page checks every few seconds
instead, so a missed event only means a short delay, never a lost message.
"""
from __future__ import annotations

import logging

from django.core.cache import cache
from django.db import transaction

logger = logging.getLogger('teamchat')

ONLINE_SECONDS = 75            # a window says it is still here every 30 seconds
FOCUS_SECONDS = 75


def group_for(user_id: int) -> str:
    return f'tc.u.{user_id}'


def _send(user_ids, event: dict) -> None:
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        layer = get_channel_layer()
        if layer is None:
            return
        send = async_to_sync(layer.group_send)
        for uid in set(user_ids):
            send(group_for(uid), {'type': 'tc.event', 'event': event})
    except Exception:  # live delivery is a convenience; the page catches up by itself
        logger.warning('Team Chat live event not delivered', exc_info=True)


def notify_users(user_ids, event: dict) -> None:
    """Send after the database change is saved, so a window that reacts at once finds the new data."""
    ids = [u for u in set(user_ids) if u]
    if not ids:
        return
    transaction.on_commit(lambda: _send(ids, event))


# ---- presence

def mark_online(user_id: int, state: str = 'online') -> None:
    cache.set(f'tc:on:{user_id}', state, ONLINE_SECONDS)


def mark_offline(user_id: int) -> None:
    cache.delete(f'tc:on:{user_id}')
    cache.delete(f'tc:focus:{user_id}')


def presence_of(user_ids) -> dict:
    keys = {f'tc:on:{u}': u for u in user_ids}
    found = cache.get_many(list(keys)) if keys else {}
    return {keys[k]: v for k, v in found.items()}


def set_focus(user_id: int, conversation_id: int | None) -> None:
    if conversation_id:
        cache.set(f'tc:focus:{user_id}', int(conversation_id), FOCUS_SECONDS)
    else:
        cache.delete(f'tc:focus:{user_id}')


def is_watching(user_id: int, conversation_id: int) -> bool:
    """The person has this conversation open on screen right now (no need to buzz their phone)."""
    return cache.get(f'tc:focus:{user_id}') == conversation_id
