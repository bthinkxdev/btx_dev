"""Changing records for the person: BEE prepares a form, the person confirms it, and only then is it sent.

`propose` never saves anything. The card the person confirms is built here from the real form, not from the AI's words.
`execute` sends the confirmed form through the CRM's own view, as one transaction watched by `locks`: either the whole
change is saved or none of it is.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from copy import deepcopy
from urllib.parse import urlsplit

from django.contrib import messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction

from crm.core import audit
from crm.core.middleware import audit_channel

from . import browse, locks, pages
from .browse import ROW, STUDIO_UPLOAD, Refused

logger = logging.getLogger('crm.desk')

# changes that are never made, whatever the page offers (the database lock catches anything these miss)
INVOICES = 'Existing invoices are locked: I can create new ones and read them, but never edit, issue, cancel or delete one.'
PAYMENTS = 'Payment records are locked: I can record new payments and read them, but not edit, verify, allocate or delete them.'
EXPENSES = 'Expenses are locked: I can submit new ones and read them, but not edit, approve, pay or delete them.'
LOCKED_PAGES = [
    (r'^/crm/invoices/(\d+/|remind/)', INVOICES),
    (r'^/crm/payments/(\d+/|allocation/)', PAYMENTS),
    (r'^/crm/refunds/\d+/', PAYMENTS),
    (r'^/crm/gateway-events/\d+/', PAYMENTS),
    (r'^/crm/tds-receivable/\d+/', PAYMENTS),
    (r'^/crm/expenses/\d+/', EXPENSES),
]
DANGER = re.compile(r'delet|archiv|remov|cancel|void|reject|deactivat|reset|merge|terminat|offboard|exit|revoke|unlock|'
                    r'\blost\b|/settings/(users|roles|gateway)/', re.I)
MAX_ROWS = 100


def guard_change(action: str) -> None:
    if action == STUDIO_UPLOAD:
        return
    browse.check_path(action)
    for pattern, why in LOCKED_PAGES:
        if re.match(pattern, urlsplit(action).path):
            raise Refused(why)


# ------------------------------------------------------------------ filling a form
def _add_rows(form: pages.Form, names) -> None:
    """Add the list rows (quotation lines and the like) that the values mention, from the screen's blank row."""
    for name in names:
        found = ROW.match(name)
        if not found or name in form.fields:
            continue
        prefix, index, column = found.group(1), int(found.group(2)), found.group(3)
        total = form.fields.get(f'{prefix}-TOTAL_FORMS')
        if total is None or column not in form.rows.get(prefix, {}) or index >= MAX_ROWS:
            continue
        for each, blank in form.rows[prefix].items():
            key = f'{prefix}-{index}-{each}'
            if key not in form.fields:
                form.fields[key] = deepcopy(blank)
                form.fields[key].name = key
        total.value = str(max(int(total.value or 0), index + 1))


def _match(fld: pages.Field, value) -> list[str]:
    """The option value(s) meant by `value`, which may be a value or a label."""
    if isinstance(value, list):
        wanted = value
    elif fld.multiple or fld.kind == 'checkbox':
        wanted = [v for v in str(value).split(',') if v.strip()]
    else:
        wanted = [value]
    out = []
    for item in wanted:
        text = str(item).strip().lower()
        hit = [o for o in fld.options if o[0].lower() == text] or [o for o in fld.options if o[1].lower() == text]
        if not hit and text:
            hit = [o for o in fld.options if text in o[1].lower()]
        if len(hit) != 1:
            near = [o[1] or o[0] for o in (hit or fld.options)[:30]]
            raise Refused(f'{fld.label}: "{item}" is {"unclear" if hit else "not one of the choices"}. Choices: {", ".join(near)}')
        out.append(hit[0][0])
    return out


# what choosing a service fills into its line on screen: (column, key in the page's price list)
FROM_SERVICE = (('description', 'description'), ('sac_code', 'sac'), ('unit', 'unit'), ('unit_price', 'price'),
                ('taxability', 'taxability'), ('tax_rate', 'rate'))


def _fill_from_service(form: pages.Form, values: dict, data: dict) -> dict:
    """When a line's service is chosen, copy its details into the columns that were not given, as the screen does."""
    filled = {}
    for name in list(values):
        found = ROW.match(name)
        if not found or found.group(3) != 'service' or found.group(1) not in form.rows:
            continue
        entry = form.catalog.get(str((data.get(name) or [''])[0]))
        if not entry:
            continue
        for column, key in FROM_SERVICE:
            target = f'{found.group(1)}-{found.group(2)}-{column}'
            fld = form.fields.get(target)
            if fld is None or target in values or entry.get(key) in (None, ''):
                continue
            value = str(entry[key])
            if fld.options:
                if value not in [o[0] for o in fld.options]:
                    continue
                data[target] = [value]
            else:
                data[target] = value
            filled[target] = value
    return filled


def build_data(form: pages.Form, values: dict, button: list, files=None, filled: dict | None = None) -> dict:
    """What a browser would send: the form as it is on the page, with `values` changed. `files(ref)` gives an attachment."""
    _add_rows(form, values)
    data: dict = {}
    for name, fld in form.fields.items():
        if fld.disabled or fld.kind in ('file', 'password'):
            continue
        if fld.kind == 'select':
            data[name] = list(fld.chosen)
        elif fld.kind in ('checkbox', 'radio'):
            if fld.chosen:
                data[name] = list(fld.chosen)
        else:
            data[name] = fld.value
    for name, value in values.items():
        fld = form.fields.get(name)
        if fld is None:
            if name.startswith('duplicate_'):        # asked only after a possible duplicate has been found
                data[name] = str(value)
                continue
            known = ', '.join(f.name for f in browse.visible(form)) or 'none'
            raise Refused(f'This form has no field called {name}. Its fields: {known}')
        if not browse.editable(fld):
            raise Refused(f'{fld.label} has to be filled in on screen.')
        if fld.kind == 'file':
            refs = value if isinstance(value, list) else [v for v in re.split(r'[,\s]+', str(value)) if v]
            if not refs:
                continue
            if files is None:
                raise Refused('Attach the file to the chat first.')
            if len(refs) > 1 and not fld.multiple:
                raise Refused(f'{fld.label} takes one file.')
            data[name] = [files(ref) for ref in refs]
        elif browse.is_switch(fld):
            data.pop(name, None)
            if str(value).strip().lower() in ('yes', 'true', 'on', '1'):
                data[name] = [fld.options[0][0]]
        elif fld.options:
            data[name] = _match(fld, value)
        elif isinstance(value, bool):
            data[name] = 'on' if value else ''
        else:
            data[name] = '' if value is None else str(value)
    copied = _fill_from_service(form, values, data)
    if filled is not None:
        filled.update(copied)
    if button[0]:
        data[button[0]] = button[1]
    return data


def pick_button(form: pages.Form, wanted: str) -> list:
    if wanted:
        for b in form.buttons:
            if wanted.strip().lower() in (b[1].lower(), b[2].lower()):
                return b
        if len(form.buttons) > 1:
            raise Refused(f'There is no button "{wanted}". Buttons: {", ".join(b[2] for b in form.buttons)}')
    plain = [b for b in form.buttons if not b[0]]          # the main button, not "save and add another"
    if not plain and len({(b[0], b[1]) for b in form.buttons}) > 1:
        # "approve" and "reject" must never be guessed
        raise Refused(f'Say which button: {", ".join(b[2] or b[1] for b in form.buttons)}')
    return (plain or form.buttons or [['', '', form.title]])[0]


def _missing(form: pages.Form, data: dict) -> list[str]:
    out = []
    for fld in browse.visible(form):
        if fld.required and data.get(fld.name) in (None, '', [], ['']) and not browse.ROW.match(fld.name):
            out.append(fld.label)
    return out


def _words(fld: pages.Field, value) -> str:
    """A value as a person would read it on the screen."""
    if value in (None, '', []):
        return 'empty'
    if fld.kind == 'file':
        return ', '.join(getattr(f, 'name', str(f)) for f in value)
    if browse.is_switch(fld):
        return 'yes'
    if fld.options:
        chosen = value if isinstance(value, list) else [value]
        return ', '.join(next((o[1] or o[0] for o in fld.options if o[0] == v), v) for v in chosen)
    return str(value)


def _label(form: pages.Form, name: str) -> str:
    fld = form.fields.get(name)
    found = ROW.match(name)
    if found and found.group(1) in form.rows:
        column = fld.label if fld else found.group(3)
        return f'{found.group(1).capitalize().rstrip("s")} {int(found.group(2)) + 1}, {column.lower()}'
    return fld.label if fld else name.replace('_', ' ').capitalize()


def propose(request, path: str, ref, values: dict | None = None, button: str = '', files=None) -> dict:
    """Prepare a change and describe it for the person. Nothing is saved here."""
    path, page = browse.load(request, path)
    _, form = browse.find_form(page, ref)
    guard_change(form.action)
    if not isinstance(values, (dict, type(None))):
        raise Refused('Give the values as field names with values.')
    values = {str(k): v for k, v in (values or {}).items()}
    before = deepcopy(form.fields)
    chosen = pick_button(form, button)
    filled: dict = {}
    data = build_data(form, values, chosen, files, filled)
    missing = _missing(form, data)
    if missing:
        raise Refused('Still needed: ' + ', '.join(missing))
    lines = []
    for name in values:
        fld = form.fields.get(name)
        label = _label(form, name)
        if fld is None:
            lines.append(f'{label}: {values[name]}'[:300])
            continue
        new = _words(fld, data.get(name))
        if browse.is_switch(fld):
            new = 'yes' if name in data else 'no'
        old = before.get(name)
        old_value = (old.chosen if old.options else old.value) if old is not None and old.kind != 'file' else None
        old_words = _words(old, old_value) if old_value not in (None, '', [], ['']) else ''
        line = f'{label}: {new}'
        if old_words and old_words not in (new, 'empty'):
            line += f' (was {old_words})'
        lines.append(line[:300])
    for name in filled:                  # what the screen would fill in is shown too: it is what gets saved
        if name.rsplit('-', 1)[-1] in ('description', 'unit_price'):
            lines.append(f'{_label(form, name)}: {_words(form.fields[name], data[name])} (from the service)')
    label = chosen[2] or form.title
    title = form.title if form.title == label else f'{form.title}: {label}' if form.title else label
    # which record: an edit page is headed "Edit lead", so add the name the form currently holds
    names = (before[n].value for n in ('name', 'legal_name', 'title', 'subject') if n in before)
    current = next((v for v in names if v), '')
    record = f'{page.title}: {current}' if current and current.lower() not in page.title.lower() else page.title
    kept = {}
    for name, value in values.items():            # keep attachments as references, not as bytes
        kept[name] = value
    return {'form': {'path': path, 'action': form.action, 'title': form.title, 'button': chosen[2], 'values': kept},
            'title': title[:200], 'record': record[:200], 'lines': lines[:30],
            'danger': bool(DANGER.search(f'{urlsplit(form.action).path} {title}'))}


# ------------------------------------------------------------------ carrying it out
def _outcome(request, response, said, path: str) -> str:
    """The address to show afterwards, or Refused with what the page objected to."""
    errors = [m.text for m in said if m.level >= messages.ERROR]
    location = response.get('Location', '') if 300 <= response.status_code < 400 else ''
    if response.get('Content-Type', '').startswith('application/json'):
        body = json.loads(response.content or b'{}')
        if not body.get('ok'):
            errors.append(body.get('error') or 'It was not accepted.')
        location = body.get('url', '')
    elif not location and response.status_code != 204:
        seen = pages.read(browse.html_of(response), path).errors
        errors += seen or ['The page did not accept it.']
    if errors:
        raise Refused(' '.join(dict.fromkeys(errors))[:900])
    return location


def _upload_photos(request, data: dict) -> tuple[str, str]:
    batch, client = uuid.uuid4().hex, (data.get('client') or [''])[0]
    for upload in data.get('files') or []:
        response, said = browse.call(request, 'POST', '/crm/studio/upload/file/', {'batch': batch, 'client': client, 'file': upload})
        _outcome(request, response, said, '/crm/studio/upload/')
    response, said = browse.call(request, 'POST', '/crm/studio/upload/send/', {'batch': batch, 'note': data.get('note', '')})
    return _outcome(request, response, said, '/crm/studio/upload/'), 'The photos were sent to the studio.'


def execute(request, form_spec: dict, title: str, record: str, files=None) -> dict:
    """Send the confirmed form. Either the whole change is saved or none of it."""
    action = form_spec['action']
    guard_change(action)
    try:
        with transaction.atomic(), audit_channel('bee'):
            _, page = browse.load(request, form_spec['path'])        # fresh hidden values and record version
            same = [f for f in page.forms if f.action == action]
            form = next((f for f in same if f.title == form_spec['title']), same[0] if same else None)
            if form is None:
                raise Refused('That option is no longer on the page. Ask me again.')
            data = build_data(form, form_spec['values'], pick_button(form, form_spec.get('button', '')), files)
            with locks.locked_records():
                if action == STUDIO_UPLOAD:
                    location, said_text = _upload_photos(request, data)
                else:
                    target = urlsplit(action)
                    response, said = browse.call(request, 'POST', target.path + (f'?{target.query}' if target.query else ''), data)
                    location = _outcome(request, response, said, target.path)
                    said_text = ' '.join(m.text for m in said)
            audit.log('desk.acted', request.user, actor=request.user,
                      changes={'what': title, 'record': record, 'fields': sorted(form_spec['values'])})
    except locks.Locked as exc:
        logger.info('BEE change rolled back: %s (%s)', exc.lock.model, exc.detail)
        raise Refused(f'I stopped that and saved nothing, because it would have changed {exc.lock.what}. '
                      'Please do it on screen if it is really needed.') from exc
    try:
        url = browse.check_path(location) if location else ''
    except Refused:
        url = ''
    return {'text': said_text or 'Saved.', 'url': url}


def file_source(user):
    """`files(ref)` for one person: "A12" becomes that attachment as an upload."""
    from crm.models import BeeFile

    def get(ref):
        number = re.sub(r'^\s*A', '', str(ref).strip(), flags=re.I)
        stored = BeeFile.objects.filter(pk=number, user=user).first() if number.isdigit() else None
        if stored is None:
            raise Refused(f'There is no attached file {ref}. Attach it to the chat first.')
        return SimpleUploadedFile(stored.name, bytes(stored.data), content_type=stored.content_type or 'application/octet-stream')
    return get
