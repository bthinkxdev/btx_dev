"""Reads a CRM page the way BEE needs it: its text, its links and every form on it.

Standard library only. The forms are collected with their current values, so sending one back with a few values changed
behaves exactly like a person editing the page and pressing the button. It also understands the few things the screens
do with script:

* forms whose address and numbers are filled in by the button that opens them (`dlOpen(...)`, or by setting
  `getElementById(...).action`),
* buttons that send their form somewhere else (`formaction`),
* forms whose address is built from a word the button sets (`:action="'/x/' + verb + '/'"`),
* hidden values a button writes before opening a pop-up,
* rows of a list that are added from a blank template (quotation, invoice and contract lines),
* the service price list a line is filled from when a service is chosen,
* controls that sit outside their form and belong to it through `form="..."`.
"""
from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urljoin, urlsplit

VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr'}
SKIP = {'script', 'style', 'svg', 'template', 'noscript'}
BLOCKS = {'address', 'article', 'br', 'dd', 'div', 'dt', 'h1', 'h2', 'h3', 'h4', 'h5', 'li', 'p', 'section', 'table', 'tr', 'ul', 'ol'}
HEADINGS = {'h1', 'h2', 'h3', 'h4'}
ERROR_CLASSES = ('form-error', 'alert-error', 'alert-warning', 'errorlist')
RECORD_LINK = re.compile(r'^/crm/[a-z0-9\-/]*\d+/$')
OPENER = re.compile(r"\b\w+Open\(\s*\$store\s*,\s*'([\w-]+)'\s*,\s*'([^']*)'\s*,\s*(\{.*?\})\s*\)")
SETTER = re.compile(r"getElementById\(\s*'([\w-]+)'\s*\)\.value\s*=\s*'([^']*)'")
AIMER = re.compile(r"getElementById\(\s*'([\w-]+)'\s*\)\.action\s*=\s*'([^']*)'")
ASSIGN = re.compile(r"(?<![\w.])([A-Za-z_]\w*)\s*=\s*'([^']*)'")
ACTION_EXPR = re.compile(r"^\s*'([^']*)'\s*\+\s*([A-Za-z_]\w*)\s*\+\s*'([^']*)'\s*$")
PAIR = re.compile(r"([A-Za-z_]\w*)\s*:\s*(?:'([^']*)'|(-?\d+(?:\.\d+)?))")
LIST_NOISE = {'sort', 'dir', 'page', 'per', 'per_page', 'export'}


def tidy(text: str) -> str:
    return re.sub(r'\s+', ' ', text or '').strip()


@dataclass
class Field:
    name: str
    kind: str                                   # text, hidden, select, checkbox, radio, textarea, file, password...
    label: str = ''
    value: str = ''
    options: list = field(default_factory=list)    # [value, label] for select, radio and checkbox groups
    chosen: list = field(default_factory=list)     # selected option values
    multiple: bool = False
    required: bool = False
    disabled: bool = False
    settable: bool = False                         # a hidden value the screen fills in with script


@dataclass
class Form:
    action: str
    method: str
    title: str = ''
    heading: str = ''
    needs_reason: bool = False
    fields: dict = field(default_factory=dict)
    buttons: list = field(default_factory=list)    # [name, value, text]
    rows: dict = field(default_factory=dict)       # list prefix -> {column: blank Field}
    html_id: str = ''
    scripted: bool = False                         # the screen gives it an address only when a button opens it
    catalog: dict = field(default_factory=dict)    # service id -> what the screen fills into a line when it is chosen


@dataclass
class Page:
    title: str
    text: str
    forms: list
    errors: list
    links: list = field(default_factory=list)      # (label, address) beyond the record links shown in the text


class _Reader(HTMLParser):
    def __init__(self, path: str, only_main: bool):
        super().__init__(convert_charrefs=True)
        self.path, self.only_main = path, only_main
        self.stack: list[dict] = []
        self.chunks: list[str] = []
        self.forms: list[Form] = []
        self.errors: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.title = ''
        self.form: Form | None = None
        self.outside: dict[str, Form] = {}          # controls that name their form with form="..."
        self.labels: dict[str, str] = {}           # control id -> label text
        self.ids: list[tuple[Field, str, str]] = []  # (field, control id, option value)
        self.select: Field | None = None
        self.option: dict | None = None
        self.group = ''                            # a heading over a set of tick boxes or radios
        self.templates: dict[str, dict[str, Field]] = {}
        self.openers: list[tuple[str, str, str, str]] = []     # (pop-up, address, values, button text)
        self.assigns: list[tuple[str, str, str]] = []          # (script word, value, button text)
        self.setters: list[tuple[int, str, str, str]] = []     # (place in the text, control id, value, button text)
        self.patterned: list[tuple[Form, str, str, str]] = []  # (form, before, word, after)
        self.aimed: list[tuple[str, str, str]] = []             # (form id, address, button text)
        self.redirected: list[tuple[Form, str, list]] = []      # (form, other address, the button)
        self.catalog: dict = {}

    # ------------------------------------------------------ helpers
    def _inside(self, key: str):
        for node in reversed(self.stack):
            if key in node:
                return node
        return None

    def _visible_place(self) -> bool:
        """In the page itself, not in the header, sidebar or a screen-only pop-up."""
        return not self.only_main or bool(self._inside('main') or self._inside('modal'))

    def _owner(self, a: dict) -> Form | None:
        """The form a control belongs to."""
        name = a.get('form')
        if name:
            return self.outside.setdefault(name, Form('', 'post'))
        return self.form

    # ------------------------------------------------------ tags
    def handle_starttag(self, tag, attrs):
        a = {k: (v if v is not None else '') for k, v in attrs}
        if tag == 'input':
            self._input(a)
            return
        if tag in VOID:
            if tag == 'br':
                self.chunks.append('\n')
            return
        marks: dict = {}
        classes = a.get('class', '')
        if tag in SKIP or a.get('id') == 'crm-confirm':      # the pop-up is only used by the screen
            marks['skip'] = True
        if tag == 'script' and a.get('type') == 'application/json' and a.get('id') == 'service-catalog':
            marks['catalog'] = []
        if tag == 'main':
            marks['main'] = True
        if 'data-modal' in a:
            marks['modal'] = {'title': ''}
        hidden = 'hidden' in classes.split() or ('x-cloak' in a and 'data-modal' not in a)
        if hidden:
            marks['hidden'] = True                  # shown only by the screen's own script, so not a real message
        if any(c in classes.split() for c in ERROR_CLASSES) and not hidden and not self._inside('hidden'):
            marks['error'] = []
        if tag in ('p', 'legend') and 'form-label' in classes.split() and self.form is not None:
            marks['group'] = []
        if tag in HEADINGS:
            marks['heading'] = []
        if tag in BLOCKS:
            self.chunks.append('\n')
        if tag in ('td', 'th'):
            self.chunks.append(' | ')
        if tag == 'a' and a.get('href') and not self._inside('skip'):
            marks['link'] = {'href': a['href'], 'text': [], 'label': a.get('aria-label') or a.get('title', '')}
        click = a.get('@click') or a.get('x-on:click') or ''
        edit_data = next((v for k, v in a.items() if k.startswith('data-') and v.startswith('{')), '')
        if edit_data and 'edit(' in click:
            self.chunks.append(f' [values to use for Edit: {edit_data[:300]}] ')
        # only the page's own forms: not the header's sign out, break and search buttons
        if tag == 'form' and (self._visible_place() or 'main' in marks or 'modal' in marks) and not self._inside('skip'):
            modal = self._inside('modal')
            self.form = Form(action=urljoin(self.path, a.get('action') or self.path), method=(a.get('method') or 'get').lower(),
                             heading=modal['modal']['title'] if modal else '', title=a.get('data-confirm', ''),
                             needs_reason=a.get('data-confirm-reason') == 'required', html_id=a.get('id', ''),
                             scripted=a.get('action') == '' and bool(a.get('id')))
            pattern = ACTION_EXPR.match(a.get(':action') or a.get('x-bind:action') or '')
            if pattern:
                self.patterned.append((self.form, pattern.group(1), pattern.group(2), pattern.group(3)))
            marks['form'] = self.form
        if tag == 'label':
            marks['label'] = {'for': a.get('for', ''), 'text': [], 'controls': []}
        if tag == 'select':
            name = a.get('name', '')
            owner = self._owner(a)
            if name and (owner is not None or '__prefix__' in name):
                self.select = Field(name, 'select', label=a.get('aria-label', ''), multiple='multiple' in a,
                                    required='required' in a, disabled='disabled' in a)
                self._register(self.select, a, owner)
            marks['control'] = True
        if tag == 'option' and self.select is not None:
            self.option = {'value': a.get('value'), 'text': [], 'selected': 'selected' in a}
            marks['option'] = True
        if tag == 'textarea':
            name = a.get('name', '')
            owner = self._owner(a)
            if name and (owner is not None or '__prefix__' in name):
                f = Field(name, 'textarea', label=a.get('aria-label', ''), required='required' in a, disabled='disabled' in a)
                self._register(f, a, owner)
                marks['textarea'] = f
            marks['control'] = True
        if tag == 'button':
            owner = self._owner(a)
            marks['button'] = {'name': a.get('name', ''), 'value': a.get('value', ''), 'text': [], 'label': a.get('aria-label', ''),
                               'owner': owner if a.get('type', 'submit') == 'submit' else None, 'click': click,
                               'elsewhere': a.get('formaction', '')}
        self.stack.append({'tag': tag, **marks})

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID and tag != 'input':
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in VOID or not any(n['tag'] == tag for n in self.stack):
            return
        while self.stack:
            node = self.stack.pop()
            self._close(node)
            if node['tag'] == tag:
                break

    def _close(self, node):
        if 'heading' in node:
            text = tidy(''.join(node['heading']))
            modal = self._inside('modal')
            if modal and not modal['modal']['title']:
                modal['modal']['title'] = text
            elif not self.title and text and not modal and (not self.only_main or self._inside('main')):
                self.title = text
        if 'error' in node:
            text = tidy(''.join(node['error']))
            if text and text not in self.errors:
                self.errors.append(text)
        if 'group' in node:
            self.group = tidy(''.join(node['group']))
        if 'link' in node:
            self._link(node['link'])
        if 'label' in node:
            info = node['label']
            text = tidy(''.join(info['text']))
            if info['for']:
                self.labels[info['for']] = text
            for fld, option in info['controls']:
                if option is not None:                       # a tick box or radio inside its own label
                    for o in fld.options:
                        if o[0] == option and not o[1]:
                            o[1] = text
                elif not fld.label:
                    fld.label = text
        if 'option' in node and self.option is not None and self.select is not None:
            text = tidy(''.join(self.option['text']))
            value = self.option['value'] if self.option['value'] is not None else text
            self.select.options.append([value, text])
            if self.option['selected']:
                self.select.chosen.append(value)
            self.option = None
        if node['tag'] == 'select' and self.select is not None:
            if not self.select.chosen and self.select.options and not self.select.multiple:
                self.select.chosen = [self.select.options[0][0]]       # what a browser would send
            self.select = None
        if 'textarea' in node:
            node['textarea'].value = node['textarea'].value.lstrip('\n')
        if 'button' in node:
            self._button(node['button'])
        if 'catalog' in node:
            try:
                self.catalog = json.loads(''.join(node['catalog']))
            except ValueError:
                self.catalog = {}
        if 'form' in node:
            self.forms.append(node['form'])
            self.form = None
            self.group = ''

    def _link(self, link):
        href, text = link['href'], tidy(''.join(link['text'])) or link['label']
        if href.startswith(('http:', 'https:', 'mailto:', 'tel:', '#', 'javascript:')) or not self._visible_place():
            return
        address = urljoin(self.path, href)
        parts = urlsplit(address)
        if not parts.path.startswith('/crm/'):
            return
        if RECORD_LINK.match(parts.path) and not parts.query:
            self.chunks.append(f' ({address})')
        elif not LIST_NOISE & {k for k, _ in parse_qsl(parts.query)}:
            if re.search(r'\d|/new/|[?&]tab=', address) and address not in [a for _, a in self.links]:
                self.links.append((text[:60], address))

    def _button(self, b):
        text = tidy(''.join(b['text'])) or b['label']
        if b['owner'] is not None:
            if b['elsewhere']:
                self.redirected.append((b['owner'], b['elsewhere'], [b['name'], b['value'], text]))
            else:
                b['owner'].buttons.append([b['name'], b['value'], text])
        click = b['click']
        if not click or not self._visible_place():
            return
        for modal, url, values in OPENER.findall(click):
            self.openers.append((modal, url, values, text))
        for form_id, url in AIMER.findall(click):
            self.aimed.append((form_id, url, text))
        click = AIMER.sub('', click)
        for control, value in SETTER.findall(click):
            self.setters.append((len(self.chunks), control, value, text))
            self.chunks.append('')
        for word, value in ASSIGN.findall(SETTER.sub('', click)):
            self.assigns.append((word, value, text))

    # ------------------------------------------------------ controls
    def _register(self, fld: Field, a: dict, owner: Form | None):
        if '__prefix__' in fld.name:                # a column of the blank row a list is extended with
            prefix, _, column = fld.name.partition('-__prefix__-')
            if column:
                fld.label = fld.label or a.get('aria-label') or a.get('placeholder') or column.replace('_', ' ')
                self.templates.setdefault(prefix, {})[column] = fld
            return
        if owner is None or self._inside('skip'):
            return
        owner.fields[fld.name] = fld
        if a.get('id'):
            self.ids.append((fld, a['id'], None))
        label = self._inside('label')
        if label:
            label['label']['controls'].append((fld, None))

    def _input(self, a):
        name, kind = a.get('name', ''), (a.get('type') or 'text').lower()
        owner = self._owner(a)
        if '__prefix__' in name:
            f = Field(name, kind, value=a.get('value', ''))
            if kind in ('checkbox', 'radio'):
                f.options = [[a.get('value', 'on'), '']]
                f.chosen = [a.get('value', 'on')] if 'checked' in a else []
            self._register(f, a, owner)
            return
        if owner is None or self._inside('skip'):
            return
        if kind == 'submit':
            owner.buttons.append([name, a.get('value', ''), a.get('value', '')])
            return
        if not name or kind in ('button', 'reset', 'image') or name == 'csrfmiddlewaretoken':
            return
        label = self._inside('label')
        scripted = ':value' in a or 'x-model' in a
        if kind in ('checkbox', 'radio'):
            fld = owner.fields.get(name)
            if fld is None:
                fld = Field(name, kind, label=self.group, required='required' in a, disabled='disabled' in a)
                owner.fields[name] = fld
                self.group = ''
            value = a.get('value', 'on')
            fld.options.append([value, a.get('aria-label', '')])
            if 'checked' in a:
                fld.chosen.append(value)
            if a.get('id'):
                self.ids.append((fld, a['id'], value))
            if label:
                label['label']['controls'].append((fld, value))
            return
        fld = Field(name, kind, label=a.get('aria-label') or '', value=a.get('value', ''), required='required' in a,
                    disabled='disabled' in a, settable=kind == 'hidden' and scripted, multiple='multiple' in a)
        owner.fields[name] = fld
        if a.get('id'):
            self.ids.append((fld, a['id'], None))
        if label:
            label['label']['controls'].append((fld, None))

    # ------------------------------------------------------ text
    def handle_data(self, data):
        if self.option is not None:
            self.option['text'].append(data)
            return
        catalog = self._inside('catalog')
        if catalog:
            catalog['catalog'].append(data)
        if self._inside('skip'):
            return
        area = self._inside('textarea')
        if area:
            area['textarea'].value += data
            return
        for key in ('heading', 'error', 'group'):
            node = self._inside(key)
            if node and not (key == 'error' and (self._inside('label') or self._inside('button'))):
                node[key].append(data)
        link = self._inside('link')
        if link:
            link['link']['text'].append(data)
        button = self._inside('button')
        if button:
            button['button']['text'].append(data)
        label = self._inside('label')
        if label:
            label['label']['text'].append(data)
        if button or label or self._inside('modal') or self._inside('control'):
            return
        if not self.only_main or self._inside('main'):
            self.chunks.append(data)

    # ------------------------------------------------------ result
    def _labels(self, forms):
        for fld, control_id, option in self.ids:
            text = self.labels.get(control_id, '')
            if not text:
                continue
            if option is None:
                fld.label = text if not fld.label or '*' in text else fld.label
            else:
                for o in fld.options:
                    if o[0] == option and not o[1]:
                        o[1] = text
        for form in forms:
            for fld in form.fields.values():
                if '*' in fld.label:
                    fld.required = True
                fld.label = tidy(fld.label.replace('(required)', '').replace('*', '')) or fld.name

    def _script_values(self):
        """Hidden values the screen writes before opening a pop-up: expose them, and say which row has which."""
        by_id = {control_id: fld for fld, control_id, option in self.ids if option is None}
        for place, control, value, text in self.setters:
            fld = by_id.get(control)
            if fld is not None:
                fld.settable = True
                self.chunks[place] = f' [for {text}: {fld.name}={value}] '

    def _merge_outside(self):
        for name, extra in self.outside.items():
            target = next((f for f in self.forms if f.html_id == name), None)
            if target is None:
                continue
            for key, fld in extra.fields.items():
                existing = target.fields.get(key)
                if existing is not None and fld.options:
                    existing.options += fld.options
                    existing.chosen += fld.chosen
                else:
                    target.fields[key] = fld
            target.buttons += extra.buttons

    def _opened_forms(self) -> list[Form]:
        """One real form for every button that fills in a shared pop-up form."""
        by_id = {f.html_id: f for f in self.forms if f.html_id}
        openers = self.openers + [('', url, form_id, text) for form_id, url, text in self.aimed]
        targets = {f'form-{modal}' for modal, *_ in self.openers} | {form_id for form_id, *_ in self.aimed}
        forms = [f for f in self.forms if f.html_id not in targets and not f.scripted]
        for modal, url, values, text in openers:
            base = by_id.get(f'form-{modal}' if modal else values)
            if base is None or not url:
                continue
            values = values if modal else ''
            form = deepcopy(base)
            form.action, form.heading, form.scripted = urljoin(self.path, url), text or base.heading, False
            for key, quoted, number in PAIR.findall(values):
                if key in form.fields:
                    form.fields[key].value = quoted or number
            forms.append(form)
        return forms

    def _patterned_forms(self, forms: list[Form]) -> list[Form]:
        for base, before, word, after in self.patterned:
            if base not in forms:
                continue
            forms.remove(base)
            seen = set()
            for name, value, text in self.assigns:
                if name != word or not value or value in seen:
                    continue
                seen.add(value)
                form = deepcopy(base)
                form.action, form.heading = urljoin(self.path, f'{before}{value}{after}'), text
                forms.append(form)
        return forms

    def _redirected_forms(self, forms: list[Form]) -> list[Form]:
        for base, url, button in self.redirected:
            form = deepcopy(base)
            form.action, form.heading, form.buttons = urljoin(self.path, url), button[2], [button]
            form.needs_reason = False
            forms.append(form)
        return forms

    def result(self) -> Page:
        while self.stack:
            self._close(self.stack.pop())
        self._labels([*self.forms, *self.outside.values()])
        self._script_values()
        self._merge_outside()
        forms = self._redirected_forms(self._patterned_forms(self._opened_forms()))
        for form in forms:
            for prefix, columns in self.templates.items():
                if f'{prefix}-TOTAL_FORMS' in form.fields:
                    form.rows[prefix] = columns
                    if 'service' in columns:
                        form.catalog = self.catalog
            if form.needs_reason and 'reason' not in form.fields:
                form.fields['reason'] = Field('reason', 'textarea', label='Reason (at least 10 characters)', required=True)
            plain = next((b[2] for b in form.buttons if b[2] and not b[0]), '')
            every = ' / '.join(dict.fromkeys(b[2] for b in form.buttons if b[2]))   # approve / reject: say them all
            form.title = form.heading or plain or every or form.title.rstrip('?') or 'Send'
        lines = (tidy(line).strip(' |') for line in ''.join(self.chunks).split('\n'))
        return Page(self.title, '\n'.join(line for line in lines if line),
                    [f for f in forms if f.method == 'post'], self.errors, self.links)


def read(html: str, path: str) -> Page:
    reader = _Reader(path, only_main='<main' in html)
    reader.feed(html)
    reader.close()
    return reader.result()
