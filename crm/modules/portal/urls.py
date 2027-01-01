from django.urls import path

from . import views

urlpatterns = [
    path('account/', views.account, name='client_account'),
    path('account/invoices/<int:pk>/', views.invoice_detail, name='client_invoice'),
    path('account/invoices/<int:pk>/pdf/', views.invoice_pdf, name='client_invoice_pdf'),
    path('account/receipts/<int:pk>/pdf/', views.receipt_pdf, name='client_receipt_pdf'),
]
