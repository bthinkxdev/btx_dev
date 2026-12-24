"""
Spam protection for the public enquiry forms, without any outside service.

Four layers, cheapest first:
1. A hidden trap field that people never see and bots fill in.
2. A signed timestamp put in the page: a form posted with no stamp (a bot posting directly),
   or less than a few seconds after the page loaded, is not from a person.
3. A per-connection limit on how many enquiries can be sent in an hour.
4. A look at the text for the patterns real spam on this site has had: scam links and huge dollar
   amounts, keyboard-mash, and cold sales pitches. These are kept (flagged) rather than dropped, so a
   wrongly flagged enquiry can still be found and answered.

Layers 1 and 2 answer "sent" so a bot learns nothing; layer 3 tells a person to wait.
"""
from __future__ import annotations

import re
import time

from django.core import signing

TRAP_FIELD = 'website'           # the hidden field's name; real visitors never fill it
STAMP_FIELD = 'form_ts'
MIN_SECONDS = 3                  # nobody types a real enquiry faster than this
MAX_SECONDS = 24 * 3600          # older stamps: the page was left open, ask for a reload
_SALT = 'pages.spam.stamp'

# token states
OK, MISSING, TOO_FAST, EXPIRED = 'ok', 'missing', 'too_fast', 'expired'


def stamp() -> str:
    """A signed 'page loaded at' value for the form."""
    return signing.dumps(int(time.time()), salt=_SALT)


def check_stamp(value: str | None) -> str:
    if not value:
        return MISSING
    try:
        loaded = int(signing.loads(value, salt=_SALT))
    except (signing.BadSignature, TypeError, ValueError):
        return MISSING
    age = time.time() - loaded
    if age < MIN_SECONDS:
        return TOO_FAST
    if age > MAX_SECONDS:
        return EXPIRED
    return OK


LINK = re.compile(r'https?://|www\.', re.I)
SPAM_DOMAINS = re.compile(r'telegra\.ph|gocut\.cc|bit\.ly|tinyurl\.com|cutt\.ly|t\.me/|is\.gd/|rb\.gy', re.I)
BIG_DOLLARS = re.compile(r'\$\s?\d{1,3}(?:,\d{3}){2,}|\$\s?\d{7,}')
SCAM_WORDS = re.compile(r'\b(jackpot|casino|crypto ?currency|bitcoin|forex|lottery|earn \$)', re.I)
PITCH = re.compile(
    r'(just visited|took a (?:quick )?look at|came across|was (?:on|checking) your (?:site|website))\s+(?:your\s+)?'
    r'(?:site|website|bthinkx\.com)'
    r'|our prices start'
    r'|\bfrom \$\s?\d'
    r'|use code\b'
    r'|\bseo articles?\b'
    r'|guest posts?\b|backlinks?\b'
    r'|investment, financing'
    r'|reaching out on behalf of',
    re.I)
WORD = re.compile(r'[A-Za-z]+')


def screen(message: str) -> str:
    """Why this text looks like spam, or '' when it looks like a real enquiry."""
    text = message or ''
    if SPAM_DOMAINS.search(text):
        return 'link to a short-link or spam site'
    if len(LINK.findall(text)) > 2:
        return 'many links'
    if BIG_DOLLARS.search(text) or SCAM_WORDS.search(text):
        return 'money scam wording'
    words = WORD.findall(text)
    if len(words) >= 3 and sum(len(w) >= 12 for w in words) / len(words) >= 0.5:
        return 'random letters'
    if PITCH.search(text):
        return 'sales pitch to us'
    return ''
