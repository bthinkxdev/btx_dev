"""ASGI entry point. Normal pages are served by gunicorn (WSGI); this serves Team Chat's live connection at /ws/chat/,
run by its own small process (uvicorn config.asgi:application on 127.0.0.1:8081, which nginx's /ws/ forwards to)."""
import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

django_asgi_app = get_asgi_application()

from channels.auth import AuthMiddlewareStack  # noqa: E402  (needs Django set up first)
from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from channels.security.websocket import AllowedHostsOriginValidator  # noqa: E402

from teamchat.security import SameSiteOnly  # noqa: E402

from teamchat.routing import websocket_urlpatterns  # noqa: E402

application = ProtocolTypeRouter({
    'http': django_asgi_app,
    'websocket': SameSiteOnly(AllowedHostsOriginValidator(AuthMiddlewareStack(URLRouter(websocket_urlpatterns)))),
})
