from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.exceptions import APIException
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from audit.services import audited_create, audited_update
from core.permissions import CanAccessProcurement, IsStoreManager
from requisitions.models import PurchaseOrder

from .models import GoodsReceipt
from .serializers import (
    GoodsReceiptFilterSerializer,
    GoodsReceiptSerializer,
    GoodsReceiptWriteSerializer,
    StorePurchaseOrderDetailSerializer,
    StorePurchaseOrderSerializer,
)
from .services import (
    is_receiving_eligible,
    po_line_progress,
    purchase_order_matches,
    verified_receipt_totals,
)


class IsReceivingStoreManager(IsStoreManager):
    """Require the receiving role even when the account also has staff privileges."""

    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.groups.filter(
            name__iexact="Store Manager",
        ).exists()


class VerifiedReceiptConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "A verified goods receipt cannot be edited."


class StorePurchaseOrderListView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = StorePurchaseOrderSerializer

    @extend_schema(
        tags=["STORES"],
        parameters=[OpenApiParameter("q", str, description="Search PO, supplier, requisition, or department.")],
        responses=StorePurchaseOrderSerializer(many=True),
    )
    def get(self, request):
        query = request.query_params.get("q", "").strip().casefold()
        orders = PurchaseOrder.objects.filter(
            delivery_status=PurchaseOrder.DeliveryStatus.SENT, disputed_at__isnull=True,
        ).order_by("-generated_at", "-pk")
        candidates = [order for order in orders if not query or purchase_order_matches(order, query)]
        received = verified_receipt_totals([order.pk for order in candidates])
        eligible = []
        for order in candidates:
            progress = list(po_line_progress(order, received.get(order.pk, {})))
            if is_receiving_eligible(order, progress):
                order.outstanding_qty = sum(line["outstanding_qty"] for line in progress)
                eligible.append(order)
        page = self.paginate_queryset(eligible)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)


class StorePurchaseOrderDetailView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = StorePurchaseOrderDetailSerializer

    @extend_schema(tags=["STORES"], responses=StorePurchaseOrderDetailSerializer)
    def get(self, request, pk):
        order = get_object_or_404(PurchaseOrder, pk=pk, dispatched_at__isnull=False)
        order.lines = list(po_line_progress(order))
        order.outstanding_qty = sum(line["outstanding_qty"] for line in order.lines)
        return Response(self.get_serializer(order).data)


def _po_reference_id(reference):
    prefix, _, number = reference.strip().upper().partition("-")
    if prefix == "PO" and number.isascii() and number.isdecimal() and len(number) <= 19:
        pk = int(number)
        if pk <= 2**63 - 1:
            return pk
    return None


def _receipt_queryset():
    return GoodsReceipt.objects.select_related("purchase_order").prefetch_related("lines")


class GoodsReceiptListView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = GoodsReceiptSerializer

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD"):
            return [(IsReceivingStoreManager | CanAccessProcurement)()]
        return super().get_permissions()

    @extend_schema(
        tags=["STORES"], parameters=[GoodsReceiptFilterSerializer],
        responses=GoodsReceiptSerializer(many=True),
    )
    def get(self, request):
        filters = GoodsReceiptFilterSerializer(data=request.query_params)
        filters.is_valid(raise_exception=True)
        params = filters.validated_data
        receipts = _receipt_queryset()
        if "status" in params:
            receipts = receipts.filter(status=params["status"])
        if "po_number" in params:
            receipts = receipts.filter(purchase_order_id=_po_reference_id(params["po_number"]))
        if "supplier" in params:
            receipts = receipts.filter(purchase_order__supplier_id=params["supplier"])
        kampala = ZoneInfo("Africa/Kampala")
        if "date_from" in params:
            receipts = receipts.filter(received_at__gte=datetime.combine(params["date_from"], time.min, kampala))
        if "date_to" in params and params["date_to"] < date.max:
            next_day = params["date_to"] + timedelta(days=1)
            receipts = receipts.filter(received_at__lt=datetime.combine(next_day, time.min, kampala))
        if params.get("search"):
            query = params["search"]
            receipts = receipts.filter(
                Q(number__icontains=query) | Q(notes__icontains=query)
                | Q(purchase_order__supplier_name__icontains=query)
                | Q(purchase_order_id=_po_reference_id(query))
            )
        page = self.paginate_queryset(receipts)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    @extend_schema(
        tags=["STORES"], request=GoodsReceiptWriteSerializer, responses={201: GoodsReceiptSerializer},
    )
    @transaction.atomic
    def post(self, request):
        serializer = GoodsReceiptWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        receipt = audited_create(serializer, request, "stores", received_by=request.user)
        return Response(self.get_serializer(receipt).data, status=status.HTTP_201_CREATED)


class GoodsReceiptDetailView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = GoodsReceiptSerializer

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD"):
            return [(IsReceivingStoreManager | CanAccessProcurement)()]
        return super().get_permissions()

    @extend_schema(tags=["STORES"], responses=GoodsReceiptSerializer)
    def get(self, request, pk):
        return Response(self.get_serializer(get_object_or_404(_receipt_queryset(), pk=pk)).data)

    @extend_schema(
        tags=["STORES"],
        request=GoodsReceiptWriteSerializer,
        responses={
            200: GoodsReceiptSerializer,
            409: inline_serializer("VerifiedGoodsReceiptConflict", fields={"detail": serializers.CharField()}),
        },
    )
    @transaction.atomic
    def patch(self, request, pk):
        receipt = get_object_or_404(GoodsReceipt.objects.select_for_update(), pk=pk)
        if receipt.status != GoodsReceipt.Status.DRAFT:
            raise VerifiedReceiptConflict()
        serializer = GoodsReceiptWriteSerializer(receipt, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        receipt = audited_update(serializer, request, "stores")
        return Response(self.get_serializer(receipt).data)
