"""Where client files (photos, voice messages, and later videos and documents) are kept, and how they are read back.

S3 when CRM_IMAGE_BUCKET is set (private bucket, server-side encryption, short-lived signed links); a private folder
otherwise. Either way the browser never gets a permanent or public address: every file is fetched through a CRM page that
checks who is asking, which then redirects to a link that works for a few minutes."""
from __future__ import annotations

import hashlib
import io
import mimetypes
import secrets
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings

ALLOWED_TYPES = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp', 'image/heic': 'heic'}
PREVIEW_SIZE = 2400            # a browser-friendly copy of a HEIC photo, for screens. The original is kept untouched.
THUMB_SIZE = 640
MAX_PIXELS = 100_000_000


MIN_NOTE = 12                 # the instructions a client must give: this many characters, or a voice message
VOICE_TYPES = {'audio/webm': 'webm', 'audio/mp4': 'm4a', 'audio/x-m4a': 'm4a', 'audio/ogg': 'ogg', 'audio/mpeg': 'mp3', 'audio/wav': 'wav'}
MAX_VOICE_BYTES = 3 * 1024 * 1024


def max_voice_seconds() -> int:
    return int(getattr(settings, 'CRM_VOICE_MAX_SECONDS', 120))


class WorkFileError(ValueError):
    """The file is not an acceptable photo. The message is safe to show the person."""


# ---- videos and documents. These can be large, so with S3 the browser sends them straight to the bucket and the CRM only checks
# afterwards. The type is decided from the file's extension (the browser's own label is often empty or wrong) and the first bytes are
# looked at once the file has arrived.
BIG_TYPES = {
    'mp4': 'video/mp4', 'm4v': 'video/x-m4v', 'mov': 'video/quicktime', 'webm': 'video/webm',
    'pdf': 'application/pdf', 'doc': 'application/msword',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'xls': 'application/vnd.ms-excel', 'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'ppt': 'application/vnd.ms-powerpoint', 'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'txt': 'text/plain', 'csv': 'text/csv', 'zip': 'application/zip',
}
VIDEO_EXT = {'mp4', 'm4v', 'mov', 'webm'}
OLE = b'\xd0\xcf\x11\xe0'
MAGIC = {                                     # extension -> a test of the first 16 bytes
    'mp4': lambda h: h[4:8] == b'ftyp', 'm4v': lambda h: h[4:8] == b'ftyp', 'mov': lambda h: h[4:8] in (b'ftyp', b'moov', b'wide', b'mdat', b'free'),
    'webm': lambda h: h[:4] == b'\x1a\x45\xdf\xa3', 'pdf': lambda h: h[:4] == b'%PDF',
    'doc': lambda h: h[:4] == OLE, 'xls': lambda h: h[:4] == OLE, 'ppt': lambda h: h[:4] == OLE,
    'docx': lambda h: h[:2] == b'PK', 'xlsx': lambda h: h[:2] == b'PK', 'pptx': lambda h: h[:2] == b'PK', 'zip': lambda h: h[:2] == b'PK',
}


def big_accept() -> str:
    return ','.join('.' + e for e in BIG_TYPES)


def extension_of(name: str) -> str:
    return (name.rsplit('.', 1)[-1] if '.' in (name or '') else '').lower()


def is_big(name: str) -> bool:
    return extension_of(name) in BIG_TYPES


def max_big_bytes(ext: str) -> int:
    mb = getattr(settings, 'CRM_VIDEO_MAX_MB', 500) if ext in VIDEO_EXT else getattr(settings, 'CRM_DOC_MAX_MB', 50)
    return int(mb) * 1024 * 1024


def max_server_bytes() -> int:
    """Without S3 a file comes through the CRM itself, so the limit is the web server's."""
    return int(getattr(settings, 'CRM_SERVER_UPLOAD_MB', 25)) * 1024 * 1024


def check_big(name: str, size: int, *, direct: bool) -> tuple:
    """Is this video or document acceptable? Returns (canonical type, extension). `direct` is True when the browser sends it to S3."""
    ext = extension_of(name)
    if ext not in BIG_TYPES:
        raise WorkFileError(f'{name or "That file"} is not a file type we can take. Send a photo, an MP4 or MOV video, a PDF, an Office document, a text file or a ZIP.')
    try:
        size = int(size)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        raise WorkFileError(f'{name} is empty.')
    limit = max_big_bytes(ext) if direct else min(max_big_bytes(ext), max_server_bytes())
    if size > limit:
        raise WorkFileError(f'{name} is larger than {limit // (1024 * 1024)} MB. Send a smaller file or share a link instead.')
    return BIG_TYPES[ext], ext


def looks_right(ext: str, head: bytes) -> bool:
    test = MAGIC.get(ext)
    return True if test is None else bool(head and test(head[:16]))


def big_key(task_pk: int, client_pk: int, ext: str) -> str:
    return f'client-{client_pk}/task-{task_pk}/file-{secrets.token_hex(10)}.{ext}'


@dataclass
class Processed:
    data: bytes
    thumb: bytes
    mime: str
    ext: str
    width: int
    height: int
    sha256: str
    preview: bytes | None = None      # a JPEG copy for screens, only for formats browsers cannot show (HEIC)


def max_bytes() -> int:
    return int(getattr(settings, 'CRM_IMAGE_MAX_MB', 25)) * 1024 * 1024


def process(upload) -> Processed:
    """Read an uploaded file, check it really is a JPEG, PNG or WebP photo, and make a small preview.
    The original bytes are kept exactly as sent."""
    from PIL import Image, ImageOps, UnidentifiedImageError
    name = getattr(upload, 'name', 'photo')
    data = upload.read() if hasattr(upload, 'read') else bytes(upload)
    if not data:
        raise WorkFileError(f'{name} is empty.')
    if len(data) > max_bytes():
        raise WorkFileError(f'{name} is larger than {settings.CRM_IMAGE_MAX_MB} MB. Send a smaller photo.')
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        import pillow_heif                      # iPhone photos (HEIC / HEIF)
        pillow_heif.register_heif_opener()
    except ImportError:                         # not installed: HEIC is refused with a clear message below
        pass
    try:
        img = Image.open(io.BytesIO(data))
        img.verify()
        img = Image.open(io.BytesIO(data))
        fmt = (img.format or '').upper()
        width, height = img.size
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise WorkFileError(f'{name} is not a photo we can read. Send a JPEG, PNG, WebP or HEIC picture.') from None
    mime = {'JPEG': 'image/jpeg', 'PNG': 'image/png', 'WEBP': 'image/webp', 'HEIF': 'image/heic', 'HEIC': 'image/heic'}.get(fmt)
    if mime is None:
        raise WorkFileError(f'{name} is a {fmt.title() or "unknown"} file. Send a JPEG, PNG, WebP or HEIC picture.')
    thumb = io.BytesIO()
    preview = ImageOps.exif_transpose(img)
    preview.thumbnail((THUMB_SIZE, THUMB_SIZE))
    if preview.mode not in ('RGB', 'L'):
        preview = preview.convert('RGB')
    preview.save(thumb, 'JPEG', quality=80, optimize=True)
    preview = None
    if mime == 'image/heic':
        big = ImageOps.exif_transpose(img)
        big.thumbnail((PREVIEW_SIZE, PREVIEW_SIZE))
        if big.mode not in ('RGB', 'L'):
            big = big.convert('RGB')
        out = io.BytesIO()
        big.save(out, 'JPEG', quality=88, optimize=True)
        preview = out.getvalue()
    return Processed(data=data, thumb=thumb.getvalue(), mime=mime, ext=ALLOWED_TYPES[mime], width=width, height=height,
                     sha256=hashlib.sha256(data).hexdigest(), preview=preview)


PROOF_SIZE = 1600              # a watermarked draft is big enough to judge on any screen, too small to print or publish well
FONT_PATHS = ('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf', 'C:/Windows/Fonts/arialbd.ttf')


def _font(size: int):
    from PIL import ImageFont
    for path in FONT_PATHS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def make_proof(data: bytes, text: str) -> bytes:
    """A watermarked copy of a draft picture for the client: smaller than the original, with the text repeated diagonally across the
    whole picture so it cannot be cropped away. The original is never touched."""
    from PIL import Image, ImageDraw, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    img.thumbnail((PROOF_SIZE, PROOF_SIZE))
    img = img.convert('RGBA')
    w, h = img.size
    size = max(14, min(w, h) // 18)
    font = _font(size)
    mark = Image.new('RGBA', (w * 2, h * 2), (0, 0, 0, 0))
    draw = ImageDraw.Draw(mark)
    box = draw.textbbox((0, 0), text, font=font)
    text_w, text_h = max(1, box[2] - box[0]), max(1, box[3] - box[1])
    step_x, step_y = int(text_w * 1.6), int(text_h * 6)              # spaced out: the design stays easy to judge, the mark cannot be cropped off
    for row, y in enumerate(range(0, h * 2, step_y)):
        for x in range(-(row % 2) * step_x // 2, w * 2, step_x):
            draw.text((x, y), text, font=font, fill=(255, 255, 255, 85), stroke_width=max(1, size // 20), stroke_fill=(0, 0, 0, 45))
    mark = mark.rotate(30, resample=Image.BICUBIC)
    left, top = (mark.width - w) // 2, (mark.height - h) // 2
    img = Image.alpha_composite(img, mark.crop((left, top, left + w, top + h))).convert('RGB')
    out = io.BytesIO()
    img.save(out, 'JPEG', quality=82, optimize=True)
    return out.getvalue()


def new_key(task_pk: int, client_pk: int, number: int, ext: str, *, thumb: bool = False, preview: bool = False, proof: bool = False) -> str:
    """A key nobody can guess, laid out so one client's files are always under their own folder."""
    token = secrets.token_hex(6)
    suffix = f'-{token}-thumb.jpg' if thumb else (f'-{token}-view.jpg' if preview else (f'-{token}-proof.jpg' if proof else f'-{token}.{ext}'))
    return f'client-{client_pk}/task-{task_pk}/v{number}{suffix}'


def _looks_like(mime: str, data: bytes) -> bool:
    """A quick look at the first bytes, so a text file renamed to .webm is refused. Nothing is decoded."""
    head = data[:16]
    if mime == 'audio/webm':
        return head[:4] == b'\x1a\x45\xdf\xa3'
    if mime in ('audio/mp4', 'audio/x-m4a'):
        return head[4:8] == b'ftyp'
    if mime == 'audio/ogg':
        return head[:4] == b'OggS'
    if mime == 'audio/mpeg':
        return head[:3] == b'ID3' or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    if mime == 'audio/wav':
        return head[:4] == b'RIFF'
    return False


def check_voice(upload, seconds) -> tuple:
    """Check a recorded voice message without processing it. Returns (bytes, mime type, file extension, seconds)."""
    data = upload.read() if hasattr(upload, 'read') else bytes(upload)
    mime = (getattr(upload, 'content_type', '') or '').split(';')[0].strip().lower()
    try:
        seconds = int(float(seconds))
    except (TypeError, ValueError):
        seconds = 0
    if not data:
        raise WorkFileError('The voice message is empty. Record it again.')
    if len(data) > MAX_VOICE_BYTES:
        raise WorkFileError('That voice message is too long. Keep it under two minutes.')
    if seconds > max_voice_seconds() + 5:
        raise WorkFileError('That voice message is too long. Keep it under two minutes.')
    if mime not in VOICE_TYPES or not _looks_like(mime, data):
        raise WorkFileError('That is not a voice recording this phone or browser can send. Please type your instructions instead.')
    return data, ('audio/mp4' if mime == 'audio/x-m4a' else mime), VOICE_TYPES[mime], max(1, min(seconds, max_voice_seconds()))


def voice_key(client_pk: int, ext: str) -> str:
    return f'client-{client_pk}/voice/{secrets.token_hex(8)}.{ext}'


class LocalStorage:
    name = 'local'

    def __init__(self):
        self.root = Path(settings.CRM_PRIVATE_MEDIA_ROOT) / 'studio'

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError('Bad storage key.')
        return path

    def put(self, key: str, data: bytes, content_type: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def read(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def open(self, key: str):
        return open(self._path(key), 'rb')

    def signed_url(self, key: str, filename: str = '', content_type: str = '', download: bool = False) -> str | None:
        return None    # served by our own page

    def presign_post(self, key: str, content_type: str, max_bytes: int):
        return None    # no direct upload: the file comes through the CRM

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def head(self, key: str):
        path = self._path(key)
        if not path.exists():
            return None
        with open(path, 'rb') as fh:
            return {'size': path.stat().st_size, 'type': '', 'start': fh.read(16)}


class S3Storage:
    name = 's3'

    def __init__(self):
        self.bucket = settings.CRM_IMAGE_BUCKET
        self.prefix = settings.CRM_IMAGE_PREFIX
        self._client = None

    @property
    def client(self):
        if self._client is None:
            import boto3
            kwargs = {'region_name': settings.CRM_IMAGE_REGION} if settings.CRM_IMAGE_REGION else {}
            self._client = boto3.client('s3', **kwargs)
        return self._client

    def _key(self, key: str) -> str:
        return f'{self.prefix}/{key}' if self.prefix else key

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=self._key(key), Body=data, ContentType=content_type,
                               ServerSideEncryption='AES256')

    def read(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=self._key(key))['Body'].read()

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(key))
            return True
        except Exception:
            return False

    def open(self, key: str):
        return io.BytesIO(self.read(key))

    def signed_url(self, key: str, filename: str = '', content_type: str = '', download: bool = False) -> str:
        params = {'Bucket': self.bucket, 'Key': self._key(key)}
        if filename:
            safe = filename.replace('"', '').replace('\r', '').replace('\n', '')
            params['ResponseContentDisposition'] = f'{"attachment" if download else "inline"}; filename="{safe}"'
        if content_type:
            params['ResponseContentType'] = content_type
        return self.client.generate_presigned_url('get_object', Params=params, ExpiresIn=int(settings.CRM_IMAGE_URL_SECONDS))

    def presign_post(self, key: str, content_type: str, max_bytes: int):
        """A one-time form the browser can post a file to, straight into the bucket. The bucket itself refuses a file larger than
        `max_bytes`, a different type, or one that is not encrypted, so the limits hold even though the CRM never sees the bytes."""
        return self.client.generate_presigned_post(
            Bucket=self.bucket, Key=self._key(key),
            Fields={'Content-Type': content_type, 'x-amz-server-side-encryption': 'AES256'},
            Conditions=[['content-length-range', 1, int(max_bytes)], {'Content-Type': content_type},
                        {'x-amz-server-side-encryption': 'AES256'}],
            ExpiresIn=3600)

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._key(key))

    def head(self, key: str):
        """The size of a stored file and its first bytes, or None when it is not there. Reads 16 bytes, never the whole file."""
        try:
            meta = self.client.head_object(Bucket=self.bucket, Key=self._key(key))
            start = self.client.get_object(Bucket=self.bucket, Key=self._key(key), Range='bytes=0-15')['Body'].read()
        except Exception:
            return None
        return {'size': int(meta.get('ContentLength', 0)), 'type': meta.get('ContentType', ''), 'start': start}


_STORAGE = None


def get_storage():
    global _STORAGE
    if _STORAGE is None:
        _STORAGE = S3Storage() if getattr(settings, 'CRM_IMAGE_BUCKET', '') else LocalStorage()
    return _STORAGE


def reset_storage():
    """For tests and settings changes."""
    global _STORAGE
    _STORAGE = None


def guess_type(name: str) -> str:
    return mimetypes.guess_type(name)[0] or 'application/octet-stream'
