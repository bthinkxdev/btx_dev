"""The CRM records that can be talked about in chat: how each is found, named, summed up on a card, and who may see it.

Every check here goes through the CRM's own permission rules (module + scope), so a card in chat never shows more than
the same person would see by opening the record. A person without access sees only that a record was shared.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from django.apps import apps
from django.db.models import Q
from django.urls import NoReverseMatch, Resolver404, resolve, reverse
from django.utils import timezone

from crm.core import permissions


def _money(v) -> str:
    try:
        from crm.templatetags.crm_tags import inr
        return inr(v)
    except Exception:  # pragma: no cover
        return f'₹{v}'


def _person(u) -> str:
    return (u.get_full_name() or u.username) if u else '—'


def _date(d) -> str:
    if not d:
        return '—'
    if hasattr(d, 'tzinfo') and getattr(d, 'hour', None) is not None:
        d = timezone.localtime(d)
        return d.strftime('%d %b %Y, %I:%M %p').replace(' 0', ' ')
    return d.strftime('%d %b %Y')


def _display(obj, name):
    getter = getattr(obj, f'get_{name}_display', None)
    return getter() if getter else getattr(obj, name, '')


@dataclass
class Kind:
    key: str
    noun: str
    model: str
    module: str
    url_name: str
    icon: str
    title: Callable
    facts: Callable                       # (obj, user) -> [(label, value)]
    search: tuple = ()
    extra_q: Callable | None = None       # (user) -> Q | None, widens the scope like the record's own list does
    visible_qs: Callable | None = None    # (user) -> queryset, replaces the module scope entirely
    select: tuple = field(default_factory=tuple)
    everyone: bool = False                # every staff member may see it (the staff directory)

    @property
    def Model(self):
        return apps.get_model(*self.model.split('.'))

    def queryset(self, user):
        """Records of this kind the person may see."""
        if user is None or not user.is_authenticated or permissions.is_client(user):
            return self.Model.objects.none()
        if self.visible_qs:
            return self.visible_qs(user)
        qs = self.Model._default_manager.all()
        if self.select:
            qs = qs.select_related(*self.select)
        if self.everyone:
            return qs
        if not permissions.has_perm(user, self.module, 'view'):
            return self.Model.objects.none()
        return permissions.scoped(qs, user, self.module, 'view', extra_q=self.extra_q(user) if self.extra_q else None)

    def get(self, object_id):
        try:
            return self.Model._default_manager.get(pk=object_id)
        except (self.Model.DoesNotExist, ValueError, TypeError):
            return None

    def can_view(self, user, obj) -> bool:
        if obj is None:
            return False
        return self.queryset(user).filter(pk=obj.pk).exists()

    def url(self, obj) -> str:
        try:
            return reverse(f'crm:{self.url_name}', args=[obj.pk])
        except NoReverseMatch:
            return ''


def _lead_extra(user):
    return Q(owner__isnull=True) if permissions.has_perm(user, 'leads', 'assign') else None


def _tasks(user):
    from crm.modules.studio import services as studio
    if not permissions.has_perm(user, 'studio', 'view'):
        from crm.models import WorkTask
        return WorkTask.objects.none()
    return studio.tasks_for(user).select_related('client', 'assignee')


def _client_facts(c, user):
    out = [('Status', _display(c, 'status')), ('Owner', _person(c.owner))]
    if permissions.has_perm(user, 'invoices', 'view'):
        from django.db.models import Sum
        from crm.models import Invoice
        from crm.models.billing import INV_OPEN
        due = permissions.scoped(Invoice.objects.filter(client=c, status__in=INV_OPEN), user, 'invoices', 'view') \
            .aggregate(t=Sum('balance'))['t']
        out.append(('Outstanding', _money(due or 0)))
    return out


KINDS: dict[str, Kind] = {k.key: k for k in [
    Kind('task', 'Task', 'crm.WorkTask', 'studio', 'studio_detail', 'tasks',
         title=lambda t: f'{t.number or "#" + str(t.pk)} {t.title}'.strip(),
         facts=lambda t, u: [('Status', _display(t, 'status')), ('Designer', _person(t.assignee)),
                             ('Deadline', _date(t.deadline)), ('Client', t.client.display_name if t.client_id else 'Internal')],
         search=('number', 'title'), visible_qs=_tasks),
    Kind('lead', 'Lead', 'crm.Lead', 'leads', 'lead_detail', 'users',
         title=lambda l: f'{l.code} {l.name}' + (f' · {l.company}' if l.company else ''),
         facts=lambda l, u: [('Stage', _display(l, 'stage')), ('Expected value', _money(l.value)), ('Owner', _person(l.owner)),
                             ('Next follow-up', _date(l.next_follow_up_at))],
         search=('name', 'company', 'phone', 'email'), extra_q=_lead_extra, select=('owner',)),
    Kind('client', 'Client', 'crm.Client', 'clients', 'client_detail', 'briefcase',
         title=lambda c: c.display_name, facts=_client_facts, search=('display_name', 'legal_name', 'phone', 'email'), select=('owner',)),
    Kind('invoice', 'Invoice', 'crm.Invoice', 'invoices', 'invoice_detail', 'invoice',
         title=lambda i: f'Invoice {i.number or "(draft)"} · {i.client.display_name}',
         facts=lambda i, u: [('Total', _money(i.total)), ('Balance due', _money(i.balance)), ('Status', _display(i, 'status')),
                             ('Due', _date(i.due_date))],
         search=('number', 'client__display_name'), select=('client',)),
    Kind('quotation', 'Quotation', 'crm.Quotation', 'quotations', 'quotation_detail', 'document',
         title=lambda q: f'Quotation {q.number or "(draft)"} · ' + (q.client.display_name if q.client_id else (q.lead.name if q.lead_id else '')),
         facts=lambda q, u: [('Total', _money(q.total)), ('Status', _display(q, 'status')), ('Valid until', _date(q.valid_until))],
         search=('number', 'title', 'client__display_name', 'lead__name'), select=('client', 'lead')),
    Kind('contract', 'Contract', 'crm.Contract', 'contracts', 'contract_detail', 'document',
         title=lambda c: f'Contract {c.number} · {c.client.display_name}',
         facts=lambda c, u: [('Status', _display(c, 'status')), ('Runs', f'{_date(c.start_date)} – {_date(c.end_date)}')],
         search=('number', 'title', 'client__display_name'), select=('client',)),
    Kind('project', 'Project', 'crm.Project', 'projects', 'project_detail', 'folder',
         title=lambda p: f'{p.code} {p.name}'.strip(),
         facts=lambda p, u: [('Status', _display(p, 'status')), ('Client', p.client.display_name if p.client_id else '—'),
                             ('Due', _date(p.due_date))],
         search=('code', 'name', 'client__display_name'), select=('client',)),
    Kind('payment', 'Payment', 'crm.Payment', 'payments', 'payment_detail', 'rupee',
         title=lambda p: f'Payment {p.receipt_number or "#" + str(p.pk)} · ' + (p.client.display_name if p.client_id else ''),
         facts=lambda p, u: [('Amount', _money(p.amount)), ('Status', _display(p, 'status')), ('Date', _date(p.payment_date)),
                             ('Method', _display(p, 'method'))],
         search=('receipt_number', 'reference_number', 'client__display_name'), select=('client',)),
    Kind('expense', 'Expense', 'crm.Expense', 'expenses', 'expense_detail', 'receipt',
         title=lambda e: f'Expense {e.number or "#" + str(e.pk)} · {e.description[:60]}',
         facts=lambda e, u: [('Total', _money(e.total)), ('Status', _display(e, 'status')), ('Bill date', _date(e.bill_date))],
         search=('number', 'description', 'bill_number')),
    Kind('ticket', 'Ticket', 'crm.Ticket', 'tickets', 'ticket_detail', 'ticket',
         title=lambda t: f'Ticket {t.number} · {t.subject}',
         facts=lambda t, u: [('Status', _display(t, 'status')), ('Priority', _display(t, 'priority')), ('Assignee', _person(t.assignee))],
         search=('number', 'subject'), select=('assignee',)),
    Kind('employee', 'Employee', 'crm.Employee', 'employees', 'employee_detail', 'user',
         title=lambda e: e.name,
         facts=lambda e, u: [('Role', e.designation or '—'), ('Department', e.department.name if e.department_id else '—')],
         search=('name', 'code', 'designation'), select=('department',), everyone=True),
]}
BY_URL = {k.url_name: k for k in KINDS.values()}


def get_kind(key: str) -> Kind | None:
    return KINDS.get(key)


def from_path(path: str):
    """A CRM address pasted into a message -> (kind, object_id), or None if it is not a record page."""
    try:
        match = resolve(path)
    except Resolver404:
        return None
    if match.namespace != 'crm' or match.url_name not in BY_URL or 'pk' not in match.kwargs:
        return None
    return BY_URL[match.url_name], str(match.kwargs['pk'])


def card(kind_key: str, object_id: str, user, label: str = '') -> dict:
    """What a person sees for a shared record. Without access: only the kind, never the details."""
    kind = KINDS.get(kind_key)
    if kind is None:
        return {'kind': kind_key, 'allowed': False, 'noun': 'Record', 'title': 'A record that no longer exists'}
    obj = kind.get(object_id)
    base = {'kind': kind.key, 'noun': kind.noun, 'icon': kind.icon, 'id': str(object_id)}
    if obj is None:
        return {**base, 'allowed': False, 'title': f'This {kind.noun.lower()} no longer exists'}
    if not kind.can_view(user, obj):
        return {**base, 'allowed': False, 'title': f'A {kind.noun.lower()} you do not have access to'}
    try:
        facts = [(a, str(b)) for a, b in kind.facts(obj, user)]
    except Exception:  # a card must never break the conversation
        facts = []
    return {**base, 'allowed': True, 'title': kind.title(obj), 'url': kind.url(obj), 'facts': facts}


LEAD_CODE = re.compile(r'^[Ll]-?(\d+)$')


def search(user, term: str, limit: int = 12) -> list[dict]:
    """The `#` picker: records whose name or number matches, only those the person may see."""
    term = (term or '').strip()
    out = []
    only = None
    if ':' in term:                                  # "invoice: 12" narrows to one kind
        head, rest = term.split(':', 1)
        if head.strip().lower() in KINDS:
            only, term = head.strip().lower(), rest.strip()
    for kind in KINDS.values():
        if only and kind.key != only:
            continue
        qs = kind.queryset(user)
        if term:
            q = Q()
            for f in kind.search:
                q |= Q(**{f'{f}__icontains': term})
            code = LEAD_CODE.match(term)
            if kind.key == 'lead' and code:              # "L-12" / "L12" is the lead's number
                q |= Q(pk=int(code.group(1)))
            qs = qs.filter(q)
        try:
            rows = list(qs.order_by('-pk')[:4 if not only else limit])
        except Exception:
            continue
        for obj in rows:
            out.append({'kind': kind.key, 'noun': kind.noun, 'icon': kind.icon, 'id': str(obj.pk), 'title': kind.title(obj)})
    return out[:limit]

