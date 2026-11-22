"""Finance invoice recording, retrieval, and decisions."""

from pathlib import Path

from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import NotFound
from rest_framework.generics import GenericAPIView
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from core.payment_evidence import EVIDENCE_FORMATS
from core.permissions import CanAccessFinance
from requisitions.models import PurchaseOrder

from .models import SupplierInvoice
from .serializers import (
    InvoiceListFilterSerializer,
    InvoiceReasonSerializer,
    InvoiceVerifySerializer,
    PurchaseOrderPaymentReadinessSerializer,
    SupplierInvoiceCreateSerializer,
    SupplierInvoiceSerializer,
)
from .services import decide_invoice, purchase_order_payment_readiness, record_invoice, recheck_invoice


class InvoiceListView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = SupplierInvoiceSerializer

    @extend_schema(tags=["FINANCE"], parameters=[InvoiceListFilterSerializer], responses=SupplierInvoiceSerializer(many=True))
    def get(self, request):
        form = InvoiceListFilterSerializer(data=request.query_params)
        form.is_valid(raise_exception=True)
        filters = form.validated_data
        invoices = SupplierInvoice.objects.select_related("purchase_order")
        for parameter, field in (
            ("status", "status"), ("match_status", "match_status"), ("supplier", "supplier_id"),
            ("po_number", "purchase_order_id"), ("requisition_reference", "requisition_id"),
            ("date_from", "invoice_date__gte"), ("date_to", "invoice_date__lte"),
        ):
            if parameter in filters:
                invoices = invoices.filter(**{field: filters[parameter]})
        if query := filters.get("q"):
            invoices = invoices.filter(
                Q(number__icontains=query) | Q(invoice_number__icontains=query) | Q(supplier__name__icontains=query),
            )
        page = self.paginate_queryset(invoices)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    @extend_schema(tags=["FINANCE"], request=SupplierInvoiceCreateSerializer, responses={201: SupplierInvoiceSerializer})
    def post(self, request):
        form = SupplierInvoiceCreateSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        invoice = record_invoice(form.validated_data, request=request)
        return Response(self.get_serializer(invoice).data, status=201)

    parser_classes = [MultiPartParser]


class InvoiceDetailView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = SupplierInvoiceSerializer

    @extend_schema(tags=["FINANCE"], responses=SupplierInvoiceSerializer)
    def get(self, request, pk):
        invoice = get_object_or_404(SupplierInvoice.objects.select_related("purchase_order"), pk=pk)
        return Response(self.get_serializer(invoice).data)


class InvoiceDocumentView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = SupplierInvoiceSerializer

    @extend_schema(tags=["FINANCE"], responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    def get(self, request, pk):
        invoice = get_object_or_404(SupplierInvoice, pk=pk)
        suffix = Path(invoice.document.name).suffix.lower()
        expected = EVIDENCE_FORMATS.get(suffix)
        if expected is None:
            raise NotFound("This invoice document is unavailable.")
        mime_type, signature = expected
        try:
            source = invoice.document.storage.open(invoice.document.name, "rb")
        except FileNotFoundError as error:
            raise NotFound("This invoice document is unavailable.") from error
        if not source.read(8).startswith(signature):
            source.close()
            raise NotFound("This invoice document is unavailable.")
        source.seek(0)
        response = FileResponse(source, as_attachment=True, filename=f"invoice-{invoice.pk}{suffix}", content_type=mime_type)
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        return response


class InvoiceRecheckView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = SupplierInvoiceSerializer

    @extend_schema(tags=["FINANCE"], request=None, responses=SupplierInvoiceSerializer)
    def post(self, request, pk):
        invoice = recheck_invoice(pk, request=request)
        return Response(self.get_serializer(invoice).data)


class InvoiceVerifyView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = SupplierInvoiceSerializer

    @extend_schema(tags=["FINANCE"], request=InvoiceVerifySerializer, responses=SupplierInvoiceSerializer)
    def post(self, request, pk):
        form = InvoiceVerifySerializer(data=request.data)
        form.is_valid(raise_exception=True)
        invoice = decide_invoice(
            pk, SupplierInvoice.Status.VERIFIED, reason=form.validated_data["override_reason"], request=request,
        )
        return Response(self.get_serializer(invoice).data)


class InvoiceRejectView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = SupplierInvoiceSerializer

    @extend_schema(tags=["FINANCE"], request=InvoiceReasonSerializer, responses=SupplierInvoiceSerializer)
    def post(self, request, pk):
        form = InvoiceReasonSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        invoice = decide_invoice(
            pk, SupplierInvoice.Status.REJECTED, reason=form.validated_data["reason"], request=request,
        )
        return Response(self.get_serializer(invoice).data)


class InvoiceHoldView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = SupplierInvoiceSerializer

    @extend_schema(tags=["FINANCE"], request=InvoiceReasonSerializer, responses=SupplierInvoiceSerializer)
    def post(self, request, pk):
        form = InvoiceReasonSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        invoice = decide_invoice(
            pk, SupplierInvoice.Status.ON_HOLD, reason=form.validated_data["reason"], request=request,
        )
        return Response(self.get_serializer(invoice).data)


class PurchaseOrderPaymentReadinessView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = PurchaseOrderPaymentReadinessSerializer

    @extend_schema(tags=["FINANCE"], responses=PurchaseOrderPaymentReadinessSerializer)
    def get(self, request, pk):
        order = get_object_or_404(PurchaseOrder.objects.select_related("requisition"), pk=pk)
        return Response(self.get_serializer(purchase_order_payment_readiness(order)).data)
