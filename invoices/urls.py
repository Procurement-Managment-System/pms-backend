from django.urls import path

from .views import (
    InvoiceDetailView,
    InvoiceDocumentView,
    InvoiceHoldView,
    InvoiceListView,
    InvoiceRecheckView,
    InvoiceRejectView,
    InvoiceVerifyView,
    PurchaseOrderPaymentReadinessView,
)


urlpatterns = [
    path("purchase-orders/<int:pk>/payment-readiness/", PurchaseOrderPaymentReadinessView.as_view(), name="finance-po-payment-readiness"),
    path("invoices/", InvoiceListView.as_view(), name="finance-invoice-list"),
    path("invoices/<int:pk>/", InvoiceDetailView.as_view(), name="finance-invoice-detail"),
    path("invoices/<int:pk>/document/", InvoiceDocumentView.as_view(), name="finance-invoice-document"),
    path("invoices/<int:pk>/recheck/", InvoiceRecheckView.as_view(), name="finance-invoice-recheck"),
    path("invoices/<int:pk>/verify/", InvoiceVerifyView.as_view(), name="finance-invoice-verify"),
    path("invoices/<int:pk>/reject/", InvoiceRejectView.as_view(), name="finance-invoice-reject"),
    path("invoices/<int:pk>/hold/", InvoiceHoldView.as_view(), name="finance-invoice-hold"),
]
