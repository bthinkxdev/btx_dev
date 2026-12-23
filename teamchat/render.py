"""Message text: what people type, what it calls out, and how it is shown.

The composer sends plain text with two kinds of tokens that it inserts when someone picks from a list:

    @[Veena](user:5)   @[everyone here](all)   @[Development](team:3)   @[BEE](bee)
    #[Invoice INV-0042 · Acme](invoice:42)

Typing @channel, @here, @everyone or @bee also works. Light formatting: **bold**, _italic_, ~strike~, `code`, ```code
blocks```, "> " quotes and "- " lists. Everything is escaped first, so nothing typed can become HTML.

A record token's label was written by the sender, who could see the record. It is only shown to people who may open the
record too; everyone else sees just "a task" / "an invoice".
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

from django.conf import settings

MENTION_RE = re.compile(r'@\[([^\]\n]{1,80})\]\((user:\d+|team:\d+|all|bee)\)')
RECORD_RE = re.compile(r'#\[([^\]\n]{1,200})\]\(([a-z]{3,20}):(\d{1,12})\)')
PLAIN_ALL_RE = re.compile(r'(?<![\w@])@(channel|here|everyone)\b', re.I)
PLAIN_BEE_RE = re.compile(r'(?<![\w@])@bee\b', re.I)
URL_RE = re.compile(r'https?://[^\s<>"\']{2,500}')
CODE_BLOCK_RE = re.compile(r'```(?:[a-zA-Z0-9_+-]{0,20}\n)?(.*?)```', re.S)


@dataclass
class Parsed:
    users: set = field(default_factory=set)
    teams: set = field(default_factory=set)
    everyone: bool = False
    bee: bool = False
    records: list = field(default_factory=list)     # [(kind, id, label)]


def _site_path(url: str) -> str | None:
    """The path of an address on this site, or None for any other site."""
    from urllib.parse import urlparse
    try:
        u = urlparse(url.rstrip('.,);'))
    except ValueError:
        return None
    base = urlparse(getattr(settings, 'SITE_BASE_URL', '') or '')
    hosts = {base.netloc} | {h for h in getattr(settings, 'ALLOWED_HOSTS', []) if h and h != '*'}
    if u.netloc and u.netloc in hosts and u.path.startswith('/crm/'):
        return u.path
    return None


def parse(body: str) -> Parsed:
    from .registry import KINDS, from_path
    p = Parsed()
    for _name, target in MENTION_RE.findall(body or ''):
        if target.startswith('user:'):
            p.users.add(int(target[5:]))
        elif target.startswith('team:'):
            p.teams.add(int(target[5:]))
        elif target == 'all':
            p.everyone = True
        elif target == 'bee':
            p.bee = True
    stripped = MENTION_RE.sub('', body or '')
    if PLAIN_ALL_RE.search(stripped):
        p.everyone = True
    if PLAIN_BEE_RE.search(stripped):
        p.bee = True
    seen = set()
    for label, kind, oid in RECORD_RE.findall(body or ''):
        if kind in KINDS and (kind, oid) not in seen:
            seen.add((kind, oid))
            p.records.append((kind, oid, label))
    for url in URL_RE.findall(body or ''):
        path = _site_path(url)
        found = from_path(path) if path else None
        if found and (found[0].key, found[1]) not in seen:
            seen.add((found[0].key, found[1]))
            p.records.append((found[0].key, found[1], ''))
    return p


def _noun(kind: str) -> str:
    from .registry import KINDS
    k = KINDS.get(kind)
    noun = k.noun.lower() if k else 'record'
    return ('an ' if noun[0] in 'aeiou' else 'a ') + noun


def plain(body: str, *, hide_records: bool = True) -> str:
    """One line of plain text: for alerts, previews and search results."""
    text = MENTION_RE.sub(lambda m: '@' + m.group(1), body or '')
    text = RECORD_RE.sub(lambda m: '#' + (_noun(m.group(2)).split(' ', 1)[1].title() if hide_records else m.group(1)), text)
    text = CODE_BLOCK_RE.sub(lambda m: m.group(1), text)
    text = re.sub(r'(\*\*|__|~~|`)', '', text)
    return ' '.join(text.split())


class _Holder:
    """Swaps finished HTML for placeholders so later formatting cannot reach inside it."""

    def __init__(self):
        self.parts = []

    def put(self, fragment: str) -> str:
        self.parts.append(fragment)
        return f'\x00{len(self.parts) - 1}\x00'

    def restore(self, text: str) -> str:
        for _ in range(3):        # placeholders can sit inside other placeholders (a link inside a quote)
            if '\x00' not in text:
                break
            text = re.sub(r'\x00(\d+)\x00', lambda m: self.parts[int(m.group(1))], text)
        return text


def _inline(text: str, hold: _Holder, allowed) -> str:
    """Escaped one-line text -> HTML. `allowed(kind, id)` says whether this viewer may open a record."""
    from .registry import KINDS

    def mention(m):
        name, target = html.unescape(m.group(1)), m.group(2)
        attrs = f' data-user="{target[5:]}"' if target.startswith('user:') else ''
        cls = 'tc-mention tc-mention-all' if target == 'all' else 'tc-mention tc-mention-bee' if target == 'bee' else 'tc-mention'
        return hold.put(f'<span class="{cls}"{attrs}>@{html.escape(name)}</span>')

    def record(m):
        label, kind, oid = html.unescape(m.group(1)), m.group(2), m.group(3)
        k = KINDS.get(kind)
        if k is None:
            return hold.put('<span class="tc-record is-locked">#record</span>')
        ok, url = allowed(kind, oid)
        if ok:
            return hold.put(f'<a class="tc-record" href="{html.escape(url)}" data-kind="{kind}" data-id="{oid}">#{html.escape(label)}</a>')
        return hold.put(f'<span class="tc-record is-locked" title="You do not have access">#{html.escape(_noun(kind))}</span>')

    def link(m):
        url = html.unescape(m.group(0))
        trail = ''
        while url and url[-1] in '.,);:!?':
            trail, url = url[-1] + trail, url[:-1]
        return hold.put(f'<a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer nofollow">{html.escape(url)}</a>') + html.escape(trail)

    text = re.sub(r'`([^`\n]{1,500})`', lambda m: hold.put(f'<code>{m.group(1)}</code>'), text)
    text = MENTION_RE.sub(mention, text)
    text = RECORD_RE.sub(record, text)
    text = URL_RE.sub(link, text)
    text = PLAIN_ALL_RE.sub(lambda m: hold.put(f'<span class="tc-mention tc-mention-all">@{m.group(1)}</span>'), text)
    text = PLAIN_BEE_RE.sub(lambda m: hold.put('<span class="tc-mention tc-mention-bee">@BEE</span>'), text)
    text = re.sub(r'\*\*(?=\S)(.+?)(?<=\S)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'(?<![\w])_(?=\S)(.+?)(?<=\S)_(?![\w])', r'<em>\1</em>', text)
    text = re.sub(r'(?<![\w~])~(?=\S)(.+?)(?<=\S)~(?![\w~])', r'<s>\1</s>', text)
    return text


def to_html(body: str, allowed) -> str:
    """The message as safe HTML for one viewer."""
    hold = _Holder()
    raw = body or ''
    raw = CODE_BLOCK_RE.sub(lambda m: hold.put(f'<pre><code>{html.escape(m.group(1).strip(chr(10)))}</code></pre>'), raw)
    lines = html.escape(raw, quote=False).split('\n')
    out, in_list, in_quote = [], False, False
    for line in lines:
        is_item = bool(re.match(r'^\s*(?:-|\*|•)\s+', line))
        is_quote = line.startswith('&gt; ') or line == '&gt;'
        if in_list and not is_item:
            out.append('</ul>')
            in_list = False
        if in_quote and not is_quote:
            out.append('</blockquote>')
            in_quote = False
        if is_item:
            if not in_list:
                out.append('<ul>')
                in_list = True
            out.append('<li>' + _inline(re.sub(r'^\s*(?:-|\*|•)\s+', '', line), hold, allowed) + '</li>')
        elif is_quote:
            if not in_quote:
                out.append('<blockquote>')
                in_quote = True
            out.append(_inline(line[5:], hold, allowed) + '<br>')
        else:
            out.append(_inline(line, hold, allowed) + '<br>')
    if in_list:
        out.append('</ul>')
    if in_quote:
        out.append('</blockquote>')
    result = ''.join(out)
    result = re.sub(r'(<br>)+$', '', result)
    result = result.replace('<br></blockquote>', '</blockquote>')
    return hold.restore(result)
