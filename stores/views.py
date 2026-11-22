from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.text import get_valid_filename
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.exceptions import APIException
from rest_framework.generics import GenericAPIView
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from audit.models import AuditLog
from audit.services import audited_create, audited_update, record_audit
from core.permissions import CanAccessProcurement, IsStoreManager
from notifications.models import NotificationEvent
from notifications.services import notify_users
from requisitions.models import PurchaseOrder
from suppliers.services import procurement_notification_recipients

from .models import DeliveryDiscrepancy, DiscrepancyPhoto, GoodsReceipt, VendorScore
from .serializers import (
    DeliveryDiscrepancyCreateSerializer,
    DeliveryDiscrepancySerializer,
    DiscrepancyPhotoSerializer,
    DiscrepancyPhotoUploadSerializer,
    GoodsReceiptFilterSerializer,
    GoodsReceiptSerializer,
    GoodsReceiptWriteSerializer,
    ResolveDeliveryDiscrepancySerializer,
    StorePurchaseOrderDetailSerializer,
    StorePurchaseOrderSerializer,
    VendorScoreCreateSerializer,
    VendorScoreSerializer,
    VerifiedGoodsReceiptSerializer,
)
from .services import (
    calculate_vendor_overall,
    is_receivable_status,
    is_receiving_eligible,
    lock_receipt_with_order,
    po_line_progress,
    purchase_order_matches,
    verified_receipt_totals,
    verify_receipt,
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
            dispatched_at__isnull=False,
        ).order_by("-generated_at", "-pk")
        candidates = [
            order for order in orders
            if is_receivable_status(order.status) and (not query or purchase_order_matches(order, query))
        ]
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
        order.receivable = is_receiving_eligible(order, order.lines)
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
        _, receipt = lock_receipt_with_order(pk)
        if receipt.status != GoodsReceipt.Status.DRAFT:
            raise VerifiedReceiptConflict()
        serializer = GoodsReceiptWriteSerializer(receipt, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        receipt = audited_update(serializer, request, "stores")
        return Response(self.get_serializer(receipt).data)


class ClosedDiscrepancyConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "This delivery discrepancy is already resolved."


class DeliveryDiscrepancyListView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = DeliveryDiscrepancySerializer

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD"):
            return [(IsReceivingStoreManager | CanAccessProcurement)()]
        return super().get_permissions()

    @extend_schema(tags=["STORES"], responses=DeliveryDiscrepancySerializer(many=True))
    def get(self, request, pk):
        receipt = get_object_or_404(GoodsReceipt, pk=pk)
        return Response(self.get_serializer(receipt.discrepancies.prefetch_related("photos"), many=True).data)

    @extend_schema(
        tags=["STORES"], request=DeliveryDiscrepancyCreateSerializer,
        responses={201: DeliveryDiscrepancySerializer},
    )
    @transaction.atomic
    def post(self, request, pk):
        receipt = get_object_or_404(GoodsReceipt.objects.select_for_update(), pk=pk)
        serializer = DeliveryDiscrepancyCreateSerializer(data=request.data, context={"receipt": receipt})
        serializer.is_valid(raise_exception=True)
        discrepancy = audited_create(
            serializer, request, "stores", receipt=receipt, reported_by=request.user,
        )
        notify_users(
            procurement_notification_recipients(), event=NotificationEvent.DELIVERY_DISCREPANCY,
            title="Delivery discrepancy reported",
            message=f"A {discrepancy.get_type_display().lower()} discrepancy was reported for {receipt.number}.",
            related=discrepancy, deduplication_key=f"delivery-discrepancy:{discrepancy.pk}",
        )
        return Response(self.get_serializer(discrepancy).data, status=status.HTTP_201_CREATED)


class DiscrepancyPhotoUploadView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    parser_classes = [MultiPartParser]
    serializer_class = DiscrepancyPhotoUploadSerializer

    @extend_schema(
        tags=["STORES"], request={"multipart/form-data": DiscrepancyPhotoUploadSerializer},
        responses={201: DiscrepancyPhotoSerializer},
    )
    def post(self, request, pk):
        photo = None
        try:
            with transaction.atomic():
                discrepancy = get_object_or_404(DeliveryDiscrepancy.objects.select_for_update(), pk=pk)
                if discrepancy.status != DeliveryDiscrepancy.Status.OPEN:
                    raise ClosedDiscrepancyConflict()
                if discrepancy.photos.count() >= 5:
                    raise serializers.ValidationError({"file": "A discrepancy can have at most 5 photos."})
                serializer = self.get_serializer(data=request.data)
                serializer.is_valid(raise_exception=True)
                photo = DiscrepancyPhoto(
                    discrepancy=discrepancy, uploaded_by=request.user, **serializer.validated_data,
                )
                photo.save()
                record_audit(action=AuditLog.Action.CREATE, module="stores", request=request, instance=photo)
        except Exception:
            if photo and photo.file._committed:
                photo.file.delete(save=False)
            raise
        return Response(
            DiscrepancyPhotoSerializer(photo, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
        )


class DiscrepancyPhotoDownloadView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager | CanAccessProcurement]
    serializer_class = DiscrepancyPhotoSerializer

    @extend_schema(tags=["STORES"], responses={200: OpenApiTypes.BINARY})
    def get(self, request, pk, photo_id):
        photo = get_object_or_404(DiscrepancyPhoto, pk=photo_id, discrepancy_id=pk)
        response = FileResponse(
            photo.file.open("rb"), as_attachment=True, filename=get_valid_filename(photo.original_name),
            content_type=photo.content_type,
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response


class ResolveDeliveryDiscrepancyView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = DeliveryDiscrepancySerializer

    @extend_schema(
        tags=["STORES"], request=ResolveDeliveryDiscrepancySerializer,
        responses={200: DeliveryDiscrepancySerializer},
    )
    @transaction.atomic
    def patch(self, request, pk):
        discrepancy = get_object_or_404(DeliveryDiscrepancy.objects.select_for_update(), pk=pk)
        if discrepancy.status != DeliveryDiscrepancy.Status.OPEN:
            raise ClosedDiscrepancyConflict()
        serializer = ResolveDeliveryDiscrepancySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        discrepancy.status = DeliveryDiscrepancy.Status.RESOLVED
        discrepancy.resolution_note = serializer.validated_data["resolution_note"]
        discrepancy.resolved_by = request.user
        discrepancy.resolved_at = timezone.now()
        discrepancy.save(update_fields=["status", "resolution_note", "resolved_by", "resolved_at", "updated_at"])
        record_audit(
            action=AuditLog.Action.UPDATE, module="stores", request=request, instance=discrepancy,
            details="Resolved delivery discrepancy.",
        )
        return Response(self.get_serializer(discrepancy).data)


class VerifyGoodsReceiptView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = VerifiedGoodsReceiptSerializer

    @extend_schema(tags=["STORES"], request=None, responses={200: VerifiedGoodsReceiptSerializer})
    def post(self, request, pk):
        receipt, already_verified = verify_receipt(pk, request)
        receipt.already_verified = already_verified
        return Response(self.get_serializer(receipt).data)


class VendorScoreConflict(APIException):
    status_code = status.HTTP_409_CONFLICT


class VendorScoreView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = VendorScoreSerializer

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD"):
            return [(IsReceivingStoreManager | CanAccessProcurement)()]
        return super().get_permissions()

    @extend_schema(tags=["STORES"], responses={200: VendorScoreSerializer})
    def get(self, request, pk):
        score = get_object_or_404(VendorScore, receipt_id=pk)
        return Response(self.get_serializer(score).data)

    @extend_schema(
        tags=["STORES"], request=VendorScoreCreateSerializer,
        responses={
            201: VendorScoreSerializer,
            409: inline_serializer("VendorScoreConflict", fields={"detail": serializers.CharField()}),
        },
    )
    @transaction.atomic
    def post(self, request, pk):
        receipt = get_object_or_404(GoodsReceipt.objects.select_for_update(), pk=pk)
        if receipt.status != GoodsReceipt.Status.VERIFIED:
            raise VendorScoreConflict("Only verified goods receipts can be scored.")
        if VendorScore.objects.filter(receipt=receipt).exists():
            raise VendorScoreConflict("This goods receipt already has a vendor score.")

        serializer = VendorScoreCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        score = audited_create(
            serializer, request, "stores", receipt=receipt,
            supplier_id=receipt.purchase_order.supplier_id,
            scored_by=request.user, overall=calculate_vendor_overall(serializer.validated_data),
        )
        return Response(self.get_serializer(score).data, status=status.HTTP_201_CREATED)
