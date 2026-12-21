"""Getting work out of the door properly: a quality check before the client sees it, a record of where and when it was published, and
proof of how the client approved it.

* **Quality check.** Each kind of work has a list of checks (editable by an administrator). Before work is sent to the client, someone
  other than the person who made it ticks every one against the latest version. A new version needs checking again. Results are kept.
* **Publishing.** Once approved, a coordinator plans where it goes out (channel and time). When it is live, the link is recorded. Work
  with publishing still planned cannot be marked delivered until each one is published or cancelled.
* **Approval evidence.** Every client decision is written down: who, by which route, when, and for a decision a team member recorded for
  the client, the proof (a screenshot or document) as well."""
from __future__ import annotations

import secrets

from django.db import transaction
from django.utils import timezone

from crm.core import audit, india, permissions
from crm.models import QaCheck, QaItem, WorkApproval, WorkPublication
from crm.models.work import APPROVAL_LABELS, PUB_CHANNELS

from . import briefs, storage
from . import services as svc

PUB_LABELS = dict(PUB_CHANNELS)
EVIDENCE_IMAGES = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp', 'heic': 'image/heic'}
IMAGE_MAGIC = {'jpg': lambda h: h[:2] == b'\xff\xd8', 'jpeg': lambda h: h[:2] == b'\xff\xd8', 'png': lambda h: h[:4] == b'\x89PNG',
               'webp': lambda h: h[:4] == b'RIFF', 'heic': lambda h: h[4:8] == b'ftyp'}


# ---------------------------------------------------------------- the quality check

def items_for(category: str):
    return QaItem.objects.filter(category=category, is_active=True)


def qa_state(task) -> dict:
    """Where the quality check stands for the latest version of the work."""
    items = list(items_for(task.category)) if task.has_client_step else []     # the check is for work a client will see
    version = task.latest_edit()
    if not items:
        return {'required': False, 'complete': True, 'version': version, 'rows': [], 'passed': 0, 'total': 0}
    seen = {}
    if version is not None:
        for c in QaCheck.objects.filter(task=task, version=version).select_related('checked_by'):
            seen[c.label] = c                                   # the newest result for each check wins
    rows = [{'item': i, 'check': seen.get(i.label)} for i in items]
    passed = sum(1 for r in rows if r['check'] and r['check'].passed)
    return {'required': True, 'complete': version is not None and passed == len(rows), 'version': version, 'rows': rows, 'passed': passed, 'total': len(rows)}


def can_check(user, task) -> bool:
    """Someone with a coordinator's or supervisor's say. The person who made the work does not check it themselves."""
    kinds = svc.actor_kinds(user, task)
    if not kinds & {'C', 'S'}:
        return False
    return task.assignee_id != user.pk or permissions.is_super_admin(user)


def record_qa(task, actor, results: dict) -> dict:
    """`results` maps a check's id to (passed, note). Every check on the list gets a row for this version."""
    with transaction.atomic():
        a = svc._lock(task)
        if not can_check(actor, a):
            permissions.denied(actor, svc.MODULE, 'approve', detail=f'quality check on {a}')
        if a.status not in ('internal_review', 'changes_internal'):
            raise svc.WorkError('The quality check is done while the work is in internal review.')
        version = a.latest_edit()
        if version is None:
            raise svc.WorkError('There is no finished work to check yet.')
        items = list(items_for(a.category))
        if not items:
            raise svc.WorkError('There is nothing to check for this kind of work.')
        for item in items:
            passed, note = results.get(item.pk, (False, ''))
            QaCheck.objects.create(task=a, version=version, label=item.label, passed=bool(passed), note=(note or '')[:300], checked_by=actor)
        state = qa_state(a)
        svc._event(a.requirement, 'qa', actor, f'{svc.name_of(actor)} checked the work: {state["passed"]} of {state["total"]} passed.', task=a,
                   visibility='internal', new=f'{state["passed"]}/{state["total"]}')
        audit.log('work.qa', a, actor=actor, changes={'version': version.number, 'passed': state['passed'], 'total': state['total']})
    return state


def require_qa(task):
    state = qa_state(task)
    if state['required'] and not state['complete']:
        if state['version'] is None:
            raise svc.WorkError('There is no finished work to send yet.')
        raise svc.WorkError(f'Finish the quality check before sending this to the client: {state["passed"]} of {state["total"]} checks passed on the latest version.')


# ---------------------------------------------------------------- publishing

def can_plan(user, task) -> bool:
    return task.has_client_step and 'C' in svc.actor_kinds(user, task)


def can_publish(user, task) -> bool:
    return bool(svc.actor_kinds(user, task) & {'C', 'E'})


def schedule(task, actor, *, channel: str, planned_at=None, note: str = '') -> WorkPublication:
    """Plan where this goes out. The first plan moves approved work to 'Scheduled'."""
    if channel not in PUB_LABELS:
        raise svc.WorkError('Choose where it will be published.')
    with transaction.atomic():
        a = svc._lock(task)
        if not can_plan(actor, a):
            permissions.denied(actor, svc.MODULE, 'approve', detail=f'plan publishing on {a}')
        if a.status not in ('approved', 'scheduled'):
            raise svc.WorkError('Publishing is planned once the client has approved the work.')
        pub = WorkPublication.objects.create(task=a, channel=channel, planned_at=planned_at, note=note.strip()[:300], created_by=actor)
        when = f' for {timezone.localtime(planned_at):%d %b %Y, %I:%M %p}' if planned_at else ''
        svc._event(a.requirement, 'publication', actor, f'{svc.name_of(actor)} planned publishing on {PUB_LABELS[channel]}{when}.', task=a, visibility='client',
                   client_summary=f'It is planned for {PUB_LABELS[channel]}{when}.', new=channel)
        audit.log('work.publication', a, actor=actor, changes={'channel': channel, 'planned': str(planned_at or '')})
    if a.status == 'approved':
        svc.transition(a, 'scheduled', actor)
    return pub


def _pub(pub):
    return WorkPublication.objects.select_for_update(of=('self',)).select_related('task').get(pk=pub.pk)


def mark_published(pub, actor, *, url: str = '', note: str = '') -> WorkPublication:
    url = (url or '').strip()
    if url and not briefs.valid_url(url):
        raise svc.WorkError('That link does not look right. Paste the full web address, starting with https://')
    with transaction.atomic():
        p = _pub(pub)
        a = svc._lock(p.task)
        if not can_publish(actor, a):
            permissions.denied(actor, svc.MODULE, 'edit', detail=f'publish {a}')
        if p.status != 'planned':
            raise svc.WorkError('This is already ' + p.get_status_display().lower() + '.')
        p.status, p.published_at, p.published_by, p.url = 'published', timezone.now(), actor, url[:500]
        if note.strip():
            p.note = note.strip()[:300]
        p.save(update_fields=['status', 'published_at', 'published_by', 'url', 'note'])
        ev = svc._event(a.requirement, 'published', actor, f'{svc.name_of(actor)} published it on {PUB_LABELS[p.channel]}.' + (f' {url}' if url else ''), task=a,
                   visibility='client', client_summary=f'It is live on {PUB_LABELS[p.channel]}.' + (f' {url}' if url else ''), new=p.channel)
        audit.log('work.published', a, actor=actor, changes={'channel': p.channel, 'url': url})
        svc._tell(svc.clients_of(a), actor, f'{a.number} is live on {PUB_LABELS[p.channel]}', url or '', a,
                  ev, 'work_published_client')
    return p


def cancel_publication(pub, actor, reason: str) -> WorkPublication:
    reason = (reason or '').strip()
    if len(reason) < 3:
        raise svc.WorkError('Say why this is not going out.')
    with transaction.atomic():
        p = _pub(pub)
        a = svc._lock(p.task)
        if not can_plan(actor, a):
            permissions.denied(actor, svc.MODULE, 'approve', detail=f'cancel publication on {a}')
        if p.status != 'planned':
            raise svc.WorkError('Only a planned publication can be cancelled.')
        p.status, p.note = 'cancelled', reason[:300]
        p.save(update_fields=['status', 'note'])
        svc._event(a.requirement, 'publication_cancelled', actor, f'{svc.name_of(actor)} cancelled publishing on {PUB_LABELS[p.channel]}. {reason}', task=a,
                   visibility='internal', reason=reason)
    return p


def require_published(task):
    waiting = task.publications.filter(status='planned').count()
    if waiting:
        raise svc.WorkError(f'{waiting} planned publication{"s are" if waiting != 1 else " is"} still to go out. Mark each one published, or cancel it, first.')


# ---------------------------------------------------------------- approval evidence

def _store_evidence(task, upload):
    """A screenshot or document that proves what the client said. Kept privately, shown to the team only."""
    name = getattr(upload, 'name', '') or 'evidence'
    ext = storage.extension_of(name)
    data = upload.read()
    if not data:
        raise storage.WorkFileError(f'{name} is empty.')
    if len(data) > storage.max_server_bytes():
        raise storage.WorkFileError(f'{name} is too large. Send a smaller file.')
    if ext in EVIDENCE_IMAGES:
        mime, ok = EVIDENCE_IMAGES[ext], IMAGE_MAGIC[ext](data[:16])
    elif ext in storage.BIG_TYPES and ext not in storage.VIDEO_EXT:
        mime, ok = storage.BIG_TYPES[ext], storage.looks_right(ext, data[:16])
    else:
        raise storage.WorkFileError('Attach a screenshot (JPG, PNG, WebP), a PDF or a document as proof.')
    if not ok:
        raise storage.WorkFileError(f'{name} does not look like a {ext.upper()} file.')
    key = f'client-{task.client_id}/task-{task.pk}/evidence-{secrets.token_hex(8)}.{ext}'
    storage.get_storage().put(key, data, mime)
    return key, name[:255], mime


def record_approval(task, actor, kinds, decision: str, reason: str, evidence: dict | None) -> WorkApproval:
    """Write down how the client decided. `decision` is 'approved' or 'revision'. Called in the same step as the status change."""
    evidence = evidence or {}
    on_behalf = 'K' not in kinds
    channel = 'portal' if not on_behalf else (evidence.get('channel') if evidence.get('channel') in APPROVAL_LABELS and evidence.get('channel') != 'portal' else 'other')
    key = name = mime = ''
    if on_behalf and evidence.get('file') is not None:
        key, name, mime = _store_evidence(task, evidence['file'])
    shared = (task.draft_files().filter(client_visible=True).first() if task.drafts_sent else None) or \
        task.versions.filter(kind='edit', client_visible=True).order_by('-number').first()
    approval = WorkApproval.objects.create(
        task=task, version=shared, draft=task.drafts_sent or None, decision=decision, channel=channel, on_behalf=on_behalf, recorded_by=actor,
        given_by_name=((evidence.get('given_by') or '').strip()[:150] if on_behalf else svc.name_of(actor)), note=(reason or '')[:2000],
        evidence_key=key, evidence_name=name, evidence_mime=mime)
    audit.log('work.approval', task, actor=actor, changes={'decision': decision, 'channel': channel, 'on_behalf': on_behalf, 'evidence': bool(key)})
    return approval
