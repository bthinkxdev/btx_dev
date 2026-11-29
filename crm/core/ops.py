"""Operational exceptions: raise a problem the moment it is found, keep it in front of the right person until it clears.

`raise_open` is safe to call again and again for the same problem (one open exception per key). `reconcile` closes the ones whose
condition no longer holds, so a person never has to tidy the list by hand and a fixed problem never lingers."""
from __future__ import annotations

from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from . import audit, notify


def _people(exc):
    people = [exc.owner]
    if exc.owner is not None:
        people.append(notify.manager_of(exc.owner))
    if exc.severity == 'critical' or exc.owner is None:
        people += list(notify.owners())
    return [p for p in people if p is not None]


def raise_open(kind: str, key: str, *, title: str, detail: str = '', client=None, contract=None, owner=None,
               severity: str = 'warning', url: str = ''):
    """Returns (exception, created). A second call for the same open key only refreshes the wording."""
    from crm.models import OperationalException
    created = False
    try:
        with transaction.atomic():
            exc = OperationalException.objects.create(kind=kind, key=key[:120], severity=severity, title=title[:200], detail=detail,
                                                      client=client, contract=contract, owner=owner)
        created = True
    except IntegrityError:
        exc = OperationalException.objects.get(key=key[:120], status='open')
        changed = [f for f, v in (('title', title[:200]), ('detail', detail), ('severity', severity)) if getattr(exc, f) != v]
        if changed:
            for f, v in (('title', title[:200]), ('detail', detail), ('severity', severity)):
                setattr(exc, f, v)
            exc.save(update_fields=changed + ['updated_at'])
    if created:
        audit.log('exception.raised', exc, changes={'kind': kind, 'key': key})
        link = url or reverse('crm:exception_list')
        notify.notify(_people(exc), title, body=detail[:300], url=link, event_type='ops_exception',
                      level='critical' if severity == 'critical' else 'warning', dedupe_key=f'exc:{exc.pk}')
    return exc, created


def resolve_key(key: str, note: str, actor=None) -> int:
    from crm.models import OperationalException
    qs = OperationalException.objects.filter(key=key[:120], status='open')
    n = qs.update(status='resolved', resolved_at=timezone.now(), resolved_by=actor, resolution=note[:300])
    return n


def reconcile(kind: str, still_open_keys: set, note: str) -> int:
    """Close every open exception of this kind whose key is not in `still_open_keys`."""
    from crm.models import OperationalException
    gone = OperationalException.objects.filter(kind=kind, status='open').exclude(key__in=list(still_open_keys))
    return gone.update(status='resolved', resolved_at=timezone.now(), resolution=note[:300])


def dismiss(exc, actor, reason: str):
    from django.core.exceptions import ValidationError
    if len((reason or '').strip()) < 10:
        raise ValidationError('Give a reason of at least 10 characters.')
    if exc.status != 'open':
        raise ValidationError('This exception is already closed.')
    exc.status, exc.resolved_at, exc.resolved_by, exc.resolution = 'dismissed', timezone.now(), actor, reason.strip()[:300]
    exc.save(update_fields=['status', 'resolved_at', 'resolved_by', 'resolution', 'updated_at'])
    audit.log('exception.dismissed', exc, actor=actor, reason=reason)
    return exc
