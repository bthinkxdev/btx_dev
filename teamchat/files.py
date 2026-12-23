"""Files in chat: photos (with a small preview), videos, documents and voice notes.

They are kept in the same private storage as the Task Centre's files (S3 when configured, a private folder otherwise) and
are only ever fetched through a chat page that checks the person may open the conversation.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

from django.utils import timezone

from crm.modules.studio import storage

from .models import FILE_DOC, FILE_IMAGE, FILE_VIDEO, FILE_VOICE, ChatSettings, MessageFile

IMAGE_EXT = {'jpg', 'jpeg', 'png', 'webp', 'heic', 'heif'}
GIF = 'gif'


class FileRefused(Exception):
    pass


@dataclass
class Prepared:
    kind: str
    name: str
    data: bytes
    mime: str
    ext: str
    thumb: bytes = b''
    preview: bytes = b''
    width: int = 0
    height: int = 0
    seconds: int = 0


def _limit() -> int:
    return ChatSettings.get().max_file_mb * 1024 * 1024


def prepare(upload) -> Prepared:
    """Check one uploaded file and make what it needs (a preview for photos). Raises ChatError with a clear message."""
    from .services import ChatError
    name = (getattr(upload, 'name', '') or 'file').replace('\\', '/').rsplit('/', 1)[-1][:200]
    size = getattr(upload, 'size', 0) or 0
    if size > _limit():
        raise ChatError(f'{name} is larger than {ChatSettings.get().max_file_mb} MB. Share a link to it instead.')
    ext = storage.extension_of(name)
    try:
        if ext in IMAGE_EXT:
            p = storage.process(upload)
            return Prepared(FILE_IMAGE, name, p.data, p.mime, p.ext, thumb=p.thumb, preview=p.preview or b'',
                            width=p.width, height=p.height)
        data = upload.read()
        if not data:
            raise ChatError(f'{name} is empty.')
        if ext == GIF:
            if data[:4] != b'GIF8':
                raise ChatError(f'{name} is not a real GIF picture.')
            return Prepared(FILE_IMAGE, name, data, 'image/gif', 'gif')
        mime, ext = storage.check_big(name, len(data), direct=False)
        if not storage.looks_right(ext, data[:16]):
            raise ChatError(f'The contents of {name} do not match its type.')
        if any(data.startswith(sig) for sig in (b'MZ', b'\x7fELF', b'#!')):
            raise ChatError(f'{name} looks like a program. It was refused.')
        return Prepared(FILE_VIDEO if ext in storage.VIDEO_EXT else FILE_DOC, name, data, mime, ext)
    except storage.WorkFileError as exc:
        raise ChatError(str(exc)) from None


def prepare_voice(upload, seconds) -> Prepared:
    from .services import ChatError
    try:
        data, mime, ext, secs = storage.check_voice(upload, seconds)
    except storage.WorkFileError as exc:
        raise ChatError(str(exc)) from None
    return Prepared(FILE_VOICE, f'Voice note.{ext}', data, mime, ext, seconds=secs)


def _key(ext: str, part: str = '') -> str:
    now = timezone.now()
    return f'chat/{now:%Y/%m}/{secrets.token_hex(12)}{part}.{ext}'


def attach(msg, p: Prepared) -> MessageFile:
    store = storage.get_storage()
    key = _key(p.ext)
    store.put(key, p.data, p.mime)
    thumb_key = preview_key = ''
    if p.thumb:
        thumb_key = _key('jpg', '-t')
        store.put(thumb_key, p.thumb, 'image/jpeg')
    if p.preview:
        preview_key = _key('jpg', '-p')
        store.put(preview_key, p.preview, 'image/jpeg')
    return MessageFile.objects.create(message=msg, kind=p.kind, storage_key=key, thumb_key=thumb_key, preview_key=preview_key,
                                      original_name=p.name, mime_type=p.mime, size=len(p.data), width=p.width, height=p.height,
                                      seconds=p.seconds, sha256=hashlib.sha256(p.data).hexdigest())
