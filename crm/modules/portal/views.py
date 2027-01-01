"""The customer's account page and their invoice PDFs. Staff never use these pages: they have the full client record."""
from __future__ import annotations

from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render

from crm.core import pdf, permissions
from crm.core.views import staff_required
from crm.modules.billing import services as billing

from . import services as svc


@staff_required
def account(request):
    if not permissions.is_client(request.user):
        return redirect('crm:home')
    return render(request, 'crm/portal/account.html', svc.account(request.user))


@staff_required
def invoice_detail(request, pk):
    if not permissions.is_client(request.user):
        raise Http404
    ctx = svc.invoice_detail(request.user, pk)
    if ctx is None:
        raise Http404
    return render(request, 'crm/portal/invoice.html', ctx)


@staff_required
def invoice_pdf(request, pk):
    if not permissions.is_client(request.user):
        raise Http404
    inv = svc.get_invoice(request.user, pk)
    if inv is None:
        raise Http404
    resp = HttpResponse(billing.current_pdf(inv), content_type='application/pdf')
    disp = 'attachment' if request.GET.get('download') else 'inline'
    resp['Content-Disposition'] = f'{disp}; filename="{inv.number.replace("/", "-")}.pdf"'
    return resp


@staff_required
def receipt_pdf(request, pk):
    if not permissions.is_client(request.user):
        raise Http404
    p = svc.get_receipt(request.user, pk)
    if p is None:
        raise Http404
    resp = HttpResponse(pdf.receipt_pdf(p), content_type='application/pdf')
    disp = 'attachment' if request.GET.get('download') else 'inline'
    resp['Content-Disposition'] = f'{disp}; filename="{(p.receipt_number or f"receipt-{p.pk}").replace("/", "-")}.pdf"'
    return resp
