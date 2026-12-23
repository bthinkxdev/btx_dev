"""Team Chat pages: the chat itself (one page that runs in the browser), opening a record's discussion, files, settings."""
from __future__ import annotations

from django.contrib import messages as flash
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET

from crm.core import permissions
from crm.core.views import staff_required
from crm.modules.studio import storage

from . import services as svc
from .models import ChatSettings, MessageFile


def _staff_only(request):
    if not svc.is_chat_user(request.user):
        raise Http404


@staff_required
@require_GET
def home(request, pk=None):
    _staff_only(request)
    svc.ensure_defaults()
    if pk is not None:
        conv = svc.Conversation.objects.filter(pk=pk).first()
        if conv is None or not svc.can_open(request.user, conv):
            flash.error(request, 'That conversation does not exist or you are not part of it.')
            return redirect('teamchat:chat_home')
    return render(request, 'teamchat/chat.html', {
        'page_title': 'Team Chat', 'open_id': pk or '', 'open_message': request.GET.get('m', ''), 'open_reply': request.GET.get('r', ''),
        'ws_path': '/ws/chat/',
    })


@staff_required
@require_GET
def record(request, kind, object_id):
    """The "Discuss" button on a record page: open (or start) the record's discussion."""
    _staff_only(request)
    try:
        conv = svc.record_thread(request.user, kind, object_id)
    except svc.ChatError as exc:
        flash.error(request, str(exc))
        return redirect('teamchat:chat_home')
    return redirect('teamchat:chat_conversation', pk=conv.pk)


@staff_required
@require_GET
def direct(request, user_id):
    _staff_only(request)
    other = svc.User.objects.filter(pk=user_id).first()
    try:
        conv = svc.open_direct(request.user, other) if other else None
    except svc.ChatError as exc:
        flash.error(request, str(exc))
        conv = None
    return redirect('teamchat:chat_conversation', pk=conv.pk) if conv else redirect('teamchat:chat_home')


def _ranged(request, data: bytes, mime: str, filename: str, download: bool):
    import re
    size = len(data)
    m = re.match(r'bytes=(\d*)-(\d*)$', request.headers.get('Range', '').strip())
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        else:
            start, end = max(0, size - int(m.group(2))), size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            resp = HttpResponse(status=416)
            resp['Content-Range'] = f'bytes */{size}'
            return resp
        resp = HttpResponse(data[start:end + 1], status=206, content_type=mime)
        resp['Content-Range'] = f'bytes {start}-{end}/{size}'
    else:
        resp = HttpResponse(data, content_type=mime)
    safe = filename.replace('"', '').replace('\r', '').replace('\n', '')
    resp['Content-Disposition'] = f'{"attachment" if download else "inline"}; filename="{safe}"'
    resp['Accept-Ranges'] = 'bytes'
    resp['Cache-Control'] = 'private, max-age=3600'
    resp['X-Content-Type-Options'] = 'nosniff'
    if not download and not mime.startswith(('image/', 'audio/', 'video/')) and mime != 'application/pdf':
        resp['Content-Disposition'] = f'attachment; filename="{safe}"'      # never render other files inside the site
    return resp


@staff_required
@require_GET
def file(request, pk):
    _staff_only(request)
    f = MessageFile.objects.select_related('message__conversation').filter(pk=pk).first()
    if f is None or f.message.deleted_at or f.message.purged_at or not svc.can_open(request.user, f.message.conversation):
        raise Http404
    which = request.GET.get('v', '')
    key, mime, name = f.storage_key, f.mime_type, f.original_name
    if which == 'thumb' and f.thumb_key:
        key, mime, name = f.thumb_key, 'image/jpeg', f'preview-{f.original_name}.jpg'
    elif which == 'preview' and f.preview_key:
        key, mime, name = f.preview_key, 'image/jpeg', f'{f.original_name}.jpg'
    download = request.GET.get('download') == '1'
    store = storage.get_storage()
    url = store.signed_url(key, filename=name, content_type=mime, download=download)
    if url:
        resp = redirect(url)
        resp['Cache-Control'] = 'private, no-store'
        return resp
    if not store.exists(key):
        raise Http404
    return _ranged(request, store.read(key), mime, name, download)


@staff_required
def chat_settings(request):
    """Company-wide chat rules. Owner only."""
    _staff_only(request)
    if not permissions.is_super_admin(request.user):
        permissions.denied(request.user, 'settings', 'configure', request)
    s = ChatSettings.get()
    errors = {}
    if request.method == 'POST':
        from datetime import time
        p = request.POST
        try:
            s.quiet_start = time.fromisoformat(p.get('quiet_start') or '20:00')
            s.quiet_end = time.fromisoformat(p.get('quiet_end') or '09:00')
        except ValueError:
            errors['quiet'] = 'Use times like 20:00.'
        try:
            s.retention_days = max(0, int(p.get('retention_days') or 0))
            s.max_file_mb = min(50, max(1, int(p.get('max_file_mb') or 25)))
        except ValueError:
            errors['numbers'] = 'Use whole numbers.'
        url = (p.get('call_base_url') or '').strip().rstrip('/')
        if url and not url.startswith('https://'):
            errors['call'] = 'The call address must start with https://'
        else:
            s.call_base_url = url or 'https://meet.jit.si'
        s.bee_enabled = bool(p.get('bee_enabled'))
        s.digest_enabled = bool(p.get('digest_enabled'))
        if not errors:
            s.updated_by = request.user
            s.save()
            from crm.core import audit
            audit.log('chat.settings_changed', actor=request.user, object_type='teamchat.settings', object_id='1',
                      object_repr='Team Chat settings', changes={'retention_days': s.retention_days, 'bee_enabled': s.bee_enabled,
                                                                 'digest_enabled': s.digest_enabled, 'max_file_mb': s.max_file_mb})
            flash.success(request, 'Team Chat settings saved.')
            return redirect('teamchat:chat_settings')
    return render(request, 'teamchat/settings.html', {'page_title': 'Team Chat settings', 's': s, 'errors': errors,
                                                      'back': reverse('teamchat:chat_home')})
