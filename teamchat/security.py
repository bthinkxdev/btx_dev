"""Only pages from this site may open Team Chat's live connection.

A browser sends the signed-in cookie with a WebSocket from any website, so the page's Origin is checked against the address
the connection came in on (and the CSRF trusted origins). This holds even where ALLOWED_HOSTS is '*'."""
from __future__ import annotations

from urllib.parse import urlsplit

from django.conf import settings


def _origin_host(value: str) -> str:
    parts = urlsplit(value)
    return (parts.netloc or '').lower()


class SameSiteOnly:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get('type') == 'websocket' and not self.allowed(scope):
            await send({'type': 'websocket.close', 'code': 4403})
            return None
        return await self.app(scope, receive, send)

    @staticmethod
    def allowed(scope) -> bool:
        headers = dict(scope.get('headers') or [])
        origin = headers.get(b'origin', b'').decode('latin-1')
        host = headers.get(b'host', b'').decode('latin-1').lower()
        if not origin or not host:
            return False
        got = _origin_host(origin)
        if got == host:
            return True
        trusted = {_origin_host(o) for o in getattr(settings, 'CSRF_TRUSTED_ORIGINS', [])}
        return got in trusted
