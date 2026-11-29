"""The questions asked for each kind of request, and checking the answers.

The questions live in the database (`BriefField`), seeded once from `brief_defaults.py`, so an administrator can reword, add,
reorder and switch them off. A request stores each answer together with the question as it was worded when the client answered,
so changing a question later never changes an old request."""
from __future__ import annotations

from datetime import date
from urllib.parse import urlparse

from crm.models import BriefField


def fields_for(category: str):
    """The questions currently asked for this kind of request, in order."""
    return BriefField.objects.filter(category=category, is_active=True).order_by('sort', 'id')


def valid_url(value: str) -> bool:
    try:
        u = urlparse(value.strip())
    except ValueError:
        return False
    return u.scheme in ('http', 'https') and bool(u.netloc) and ' ' not in value.strip()


def _values(post, name: str) -> list[str]:
    if hasattr(post, 'getlist'):
        raw = post.getlist(name)
    else:
        raw = post.get(name, [])
        raw = raw if isinstance(raw, (list, tuple)) else [raw]
    return [str(v).strip() for v in raw if v is not None and str(v).strip()]


def validate(category: str, post) -> tuple[list[dict], dict]:
    """Returns (the answers worth keeping, the mistakes by question key). Answers come in as `b_<key>`; a question that was not
    answered and is not required is simply left out."""
    clean, errors = [], {}
    for f in fields_for(category):
        vals = _values(post, f'b_{f.key}')
        if not vals:
            if f.required:
                errors[f.key] = f'"{f.label}" is needed.'
            continue
        if f.kind == 'multichoice':
            allowed = f.choice_list
            bad = [v for v in vals if allowed and v not in allowed]
            if bad:
                errors[f.key] = f'"{f.label}": choose from the list.'
                continue
            value = ', '.join(vals)
        else:
            value = vals[0]
            if f.kind == 'choice' and f.choice_list and value not in f.choice_list:
                errors[f.key] = f'"{f.label}": choose from the list.'
                continue
            if f.kind == 'url' and not valid_url(value):
                errors[f.key] = f'"{f.label}" must be a web address starting with http:// or https://.'
                continue
            if f.kind == 'number':
                try:
                    float(value)
                except ValueError:
                    errors[f.key] = f'"{f.label}" must be a number.'
                    continue
            if f.kind == 'date':
                try:
                    date.fromisoformat(value)
                except ValueError:
                    errors[f.key] = f'"{f.label}" must be a date.'
                    continue
        clean.append({'key': f.key, 'label': f.label, 'value': value[:2000]})
    return clean, errors


def answers_from_dict(category: str, answers: dict) -> dict:
    """The same checking for answers given as {key: value}, which is how code (and a test) passes them in."""
    post = {}
    for key, value in (answers or {}).items():
        post[f'b_{key}'] = value
    return post
