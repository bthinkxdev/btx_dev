"""Walking through the CRM for BEE: which addresses are open to her, loading a page as the signed-in person, and
describing it compactly for the AI.

Every page comes from the CRM's own views, so permissions, record scope and the audit log apply as they do on screen.
"""
from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.test import RequestFactory
from django.urls import Resolver404, resolve

from . import pages

# addresses BEE never opens, for reading or writing
CLOSED = [
    (r'^/crm/(login|logout)/', 'Signing in and out is done on screen.'),
    (r'^/crm/me/', 'Your password, two-step sign-in and profile are changed on your profile screen.'),
    (r'^/crm/(mcp|push|api|webhooks|pay|q)/', 'That is a connection or a public page, not part of your workspace.'),
    (r'^/crm/(manifest\.webmanifest|service-worker\.js)', 'That is not a page.'),
    (r'^/crm/business-staff/(chats|send|messages|changes|files)/', 'That is my own chat.'),
    (r'^/crm/files/download/', 'That is a private download link.'),
    (r'^/crm/time/(break|notice)/', 'Breaks and policy notices are handled on screen by the person themselves.'),
    (r'^/crm/hr/employees/\d+/do/reveal/', 'Revealing sensitive details is done on screen, so they never pass through me.'),
]
# values that never reach the AI and that it can never fill in
SECRET = re.compile(r'password|secret|token|api_?key|aadhaar|account_number|ifsc|bank_acc|(^|[-_])pan($|[-_])|totp|otp', re.I)
REDACT = [
    (re.compile(r'\b[A-Z]{5}\d{4}[A-Z]\b'), '[PAN hidden]'),
    (re.compile(r'\b\d{4}\s\d{4}\s\d{4}\b'), '[ID hidden]'),
    (re.compile(r'\b[A-Z]{4}0[A-Z0-9]{6}\b'), '[IFSC hidden]'),
    (re.compile(r'((?:account|a/c)\s*(?:number|no\.?)?\s*[:#]?\s*)\d{6,18}', re.I), r'\1[hidden]'),
    (re.compile(r'\b(?:sk|rk|gsk|whsec|xox[bp])[-_][A-Za-z0-9_\-]{8,}\b'), '[key hidden]'),
]
HIDE_WHILE_READING = ('crm_temp_password',)       # shown once to the person; BEE reading a page must not use it up
TEXT_PART, FORMS_BUDGET, LINKS_BUDGET = 1800, 2400, 700
MANAGEMENT = re.compile(r'-(TOTAL_FORMS|INITIAL_FORMS|MIN_NUM_FORMS|MAX_NUM_FORMS)$')
ROW = re.compile(r'^([A-Za-z_]+)-(\d{1,3})-([A-Za-z_0-9]+)$')
STUDIO_UPLOAD = 'bee:studio-upload'


class Refused(Exception):
    """Something BEE may not or cannot do. The message is shown to the person."""


class _Message(NamedTuple):
    level: int
    text: str
    tags: str = ''

    def __str__(self):
        return self.text


class _Messages(list):
    """Collects the view's success and error messages instead of showing them on the next page."""

    def add(self, level, message, extra_tags=''):
        self.append(_Message(level, str(message)))


def check_path(path: str) -> str:
    """The tidy address, or Refused."""
    parts = urlsplit(str(path or '').strip())
    if parts.scheme or parts.netloc:
        raise Refused('I only open pages inside this system.')
    clean = '/' + parts.path.lstrip('/')
    if not clean.startswith('/crm/'):
        clean = '/crm' + clean
    if not clean.endswith('/') and '.' not in clean.rsplit('/', 1)[-1]:
        clean += '/'
    if '..' in clean or '//' in clean or '%' in clean:
        raise Refused('That address is not valid.')
    for pattern, why in CLOSED:
        if re.match(pattern, clean):
            raise Refused(why)
    query = parse_qs(parts.query)
    if 'export' in query:
        raise Refused('That is a download. Give the person the link and let them open it.')
    if clean == '/crm/dashboards/owner/' and query.get('tab') == ['ai']:
        raise Refused('That page is this chat.')
    return clean + (f'?{parts.query}' if parts.query else '')


def call(request, method: str, path: str, data=None):
    """Run one CRM view as the signed-in person and return (response, messages)."""
    meta = {k: request.META[k] for k in ('HTTP_HOST', 'SERVER_NAME', 'SERVER_PORT', 'REMOTE_ADDR',
                                         'HTTP_X_FORWARDED_FOR', 'HTTP_USER_AGENT') if k in request.META}
    factory = RequestFactory()
    send = factory.post if method == 'POST' else factory.get
    inner = send(path, data if method == 'POST' else None, secure=request.is_secure(), **meta)
    inner.user, inner.session, inner.COOKIES = request.user, request.session, request.COOKIES
    inner.request_id = getattr(request, 'request_id', '')
    inner._dont_enforce_csrf_checks = True         # the real request that led here has already passed the CSRF check
    inner._messages = _Messages()
    try:
        match = resolve(inner.path_info)
    except Resolver404:
        raise Refused(f'There is no page at {path}.')
    if match.namespace != 'crm':
        raise Refused('I only open pages inside this system.')
    inner.resolver_match = match
    held = {key: request.session.pop(key) for key in HIDE_WHILE_READING if method == 'GET' and key in request.session}
    try:
        response = match.func(inner, *match.args, **match.kwargs)
        if hasattr(response, 'render') and not getattr(response, 'is_rendered', True):
            response.render()
    except Http404:
        raise Refused('That record was not found.')
    except PermissionDenied as exc:
        raise Refused(str(exc) or 'You do not have permission for that.')
    except ValidationError as exc:
        raise Refused(' '.join(exc.messages))
    finally:
        for key, value in held.items():
            request.session[key] = value
    return response, inner._messages


def html_of(response) -> str:
    if response.streaming or 'text/html' not in response.get('Content-Type', ''):
        raise Refused('That address is a file. Give the person the link to open it.')
    return response.content.decode(response.charset or 'utf-8', 'replace')


def _studio_upload_form(request) -> pages.Form:
    """The photo upload screen works by script, so it is offered to BEE as an ordinary form."""
    from crm.modules.studio.views import _is_client, _my_client, _staff_pick_clients
    mine = _my_client(request.user) if _is_client(request) else None
    clients = [mine] if mine else list(_staff_pick_clients(request.user)[:500])
    return pages.Form(action=STUDIO_UPLOAD, method='post', title='Send photos to the studio', fields={
        'client': pages.Field('client', 'select', label='Client', required=True,
                              options=[['', 'Choose the client'], *[[str(c.pk), c.display_name] for c in clients]],
                              chosen=[str(clients[0].pk) if len(clients) == 1 else '']),
        'note': pages.Field('note', 'textarea', label='What should be done with the photos', required=True),
        'files': pages.Field('files', 'file', label='Photos', multiple=True, required=True),
    })


def load(request, path: str, follow: int = 3) -> tuple[str, pages.Page]:
    path = check_path(path)
    response, _ = call(request, 'GET', path)
    if 300 <= response.status_code < 400:
        if not follow:
            raise Refused('That page keeps redirecting.')
        return load(request, response['Location'], follow - 1)
    if response.status_code == 405:
        raise Refused('That address only receives forms. Open the page that has the form.')
    if response.status_code >= 400:
        raise Refused(f'That page could not be opened ({response.status_code}).')
    page = pages.read(html_of(response), urlsplit(path).path)
    if urlsplit(path).path == '/crm/studio/upload/':
        page.forms.append(_studio_upload_form(request))
    return path, page


# ------------------------------------------------------------------ what the AI is shown
def redact(text: str) -> str:
    for pattern, put in REDACT:
        text = pattern.sub(put, text)
    return text


def editable(fld: pages.Field) -> bool:
    """May BEE fill this in? Hidden values only when the screen itself fills them in with script."""
    return not (fld.disabled or fld.kind == 'password' or SECRET.search(fld.name) or MANAGEMENT.search(fld.name)
                or (fld.kind == 'hidden' and not fld.settable))


def visible(form: pages.Form) -> list[pages.Field]:
    return [f for f in form.fields.values() if editable(f)]


def is_switch(fld: pages.Field) -> bool:
    """A single yes/no tick box (no value of its own), as opposed to a list of choices that may hold just one."""
    return fld.kind == 'checkbox' and len(fld.options) == 1 and fld.options[0][0] == 'on'


def _row_of(form: pages.Form, name: str):
    found = ROW.match(name)
    return found if found and found.group(1) in form.rows else None


def shown(fld: pages.Field, options: int = 14) -> str:
    filled = any(fld.chosen) if fld.options else bool(fld.value)
    out = fld.name + ('*' if fld.required and not filled else '')      # a ready-filled value need not be asked for
    if fld.label.lower().replace(' ', '_') != fld.name.lower():
        out += f' "{fld.label[:60]}"'
    if fld.kind == 'file':
        out += ' (attached file ids such as A12' + (', one or more)' if fld.multiple else ')')
    elif fld.options and not is_switch(fld):
        labels = [o[1] or o[0] for o in fld.options]
        out += ' [' + ' / '.join(x[:40] for x in labels[:options])
        out += (f' / +{len(labels) - options} more, type the name' if len(labels) > options else '') + ']'
        now = [o[1] or o[0] for o in fld.options if o[0] in fld.chosen and o[0] != '']
        if now:
            out += ' now=' + ', '.join(now)[:80]
    elif fld.kind == 'checkbox':
        out += ' (yes/no) now=' + ('yes' if fld.chosen else 'no')
    elif fld.value:
        out += f' now={fld.value[:80]!r}'
    elif fld.kind in ('date', 'datetime-local', 'time', 'month'):
        out += {'date': ' (date)', 'datetime-local': ' (date and time)', 'time': ' (time)', 'month': ' (month YYYY-MM)'}[fld.kind]
    return out


def field_lines(form: pages.Form, options: int = 14) -> list[str]:
    lines = [shown(f, options) for f in visible(form) if not _row_of(form, f.name)]
    for prefix, columns in form.rows.items():
        wanted = [c for c in columns.values() if c.kind != 'hidden' and not SECRET.search(c.name)]
        schema = '; '.join(shown(c, options).replace(f'{prefix}-__prefix__-', '') for c in wanted)
        lines.append(f'LIST "{prefix}" (add rows as {prefix}-0-column, {prefix}-1-column, ...): {schema}')
        rows: dict[int, list[str]] = {}
        for fld in visible(form):
            found = _row_of(form, fld.name)
            if found and found.group(1) == prefix and fld.kind != 'hidden' and found.group(3) != 'DELETE':
                value = ', '.join(o[1] or o[0] for o in fld.options if o[0] in fld.chosen and o[0]) if fld.options else fld.value
                if value:
                    rows.setdefault(int(found.group(2)), []).append(f'{found.group(3)}={value[:50]}')
        lines += [f'  existing {prefix} row {n}: ' + ', '.join(v) for n, v in sorted(rows.items())[:20]]
    return lines


def find_form(page: pages.Page, ref) -> tuple[int, pages.Form]:
    number = re.sub(r'\D', '', str(ref))
    if number and 0 < int(number) <= len(page.forms):
        return int(number), page.forms[int(number) - 1]
    raise Refused(f'There is no form {ref} on that page. It has F1 to F{len(page.forms)}.' if page.forms
                  else 'That page has no form.')


def _parts(text: str, size: int) -> list[str]:
    parts, current = [], ''
    for line in text.split('\n'):
        line = line[:size]
        if current and len(current) + len(line) + 1 > size:
            parts.append(current)
            current = ''
        current += ('\n' if current else '') + line
    return parts + [current] if current else parts


def _heading(number: int, form: pages.Form) -> str:
    ids = re.findall(r'/(\d+)/', urlsplit(form.action).path)
    choices = list(dict.fromkeys(b[2] for b in form.buttons if b[2]))
    return (f'F{number} "{form.title}"' + (f' (record {ids[-1]})' if ids else '')
            + (f' [buttons: {" / ".join(choices)}]' if len(choices) > 1 else ''))


def describe(path: str, page: pages.Page, form: str = '', part: int = 1) -> str:
    out = [f'PAGE {path} : {page.title}']
    if form:
        number, chosen = find_form(page, form)
        out.append(_heading(number, chosen) + ' in full:')
        out += field_lines(chosen, options=60) or ['no fields, just the button']
        return redact('\n'.join(out)[:5000])
    parts = _parts(page.text, TEXT_PART)
    part = min(max(part, 1), max(len(parts), 1))
    if parts:
        out.append(parts[part - 1])
    if len(parts) > 1:
        out.append(f'(text part {part} of {len(parts)}; open_page with part={part % len(parts) + 1} shows another)')
    if page.links and part == 1:
        links = []
        for label, address in page.links:          # whole addresses only
            item = f'{label} = {address}'
            if sum(map(len, links)) + len(item) <= LINKS_BUDGET:
                links.append(item)
        out.append('LINKS: ' + '; '.join(links))
    if page.forms:
        out.append('FORMS (* = required and still empty; "now=" is already filled in):')
        used = 0
        for number, each in enumerate(page.forms[:60], 1):
            line = f'{_heading(number, each)}: ' + ('; '.join(field_lines(each)) or 'no fields, just the button')
            if used + len(line) > FORMS_BUDGET:
                line = f'{_heading(number, each)} (open_page with form="F{number}" for its fields)'
            used += len(line)
            out.append(line)
        if len(page.forms) > 60:
            out.append(f'(+{len(page.forms) - 60} more forms like these; open a record\'s own page to act on it)')
    return redact('\n'.join(out))
