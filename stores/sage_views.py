import csv

from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import CanAccessProcurement

from .consumption_views import ConsumptionContentNegotiation
from .models import SageSyncRecord
from .sage import SageNotConfigured, SageStatusConflict, attempt_grn_sync, mark_grn_synced
from .sage_serializers import (
    SageMarkSyncedSerializer,
    SageSyncDetailSerializer,
    SageSyncErrorSerializer,
    SageSyncExportSerializer,
    SageSyncFilterSerializer,
    SageSyncRecordSerializer,
)
from .views import IsReceivingStoreManager


class SageSyncListView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager | CanAccessProcurement]
    serializer_class = SageSyncRecordSerializer

    @extend_schema(tags=["STORES"], parameters=[SageSyncFilterSerializer], responses=SageSyncRecordSerializer(many=True))
    def get(self, request):
        filters = SageSyncFilterSerializer(data=request.query_params)
        filters.is_valid(raise_exception=True)
        records = SageSyncRecord.objects.select_related("receipt").all()
        if status := filters.validated_data.get("status"):
            records = records.filter(status=status)
        if number := filters.validated_data.get("receipt_number"):
            records = records.filter(receipt__number__iexact=number)
        page = self.paginate_queryset(records)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)


class SageSyncDetailView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager | CanAccessProcurement]
    serializer_class = SageSyncDetailSerializer

    @extend_schema(tags=["STORES"], responses=SageSyncDetailSerializer)
    def get(self, request, pk):
        record = get_object_or_404(SageSyncRecord.objects.select_related("receipt"), pk=pk)
        return Response(self.get_serializer(record).data)


class SageSyncRetryView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = SageSyncDetailSerializer

    @extend_schema(
        tags=["STORES"], request=None,
        responses={200: SageSyncDetailSerializer, 409: SageSyncErrorSerializer},
    )
    def post(self, request, pk):
        record = get_object_or_404(SageSyncRecord.objects.only("pk"), receipt_id=pk)
        try:
            record = attempt_grn_sync(record.pk, request=request)
        except (SageNotConfigured, SageStatusConflict) as exc:
            return Response({"detail": str(exc)}, status=409)
        return Response(self.get_serializer(record).data)


class SageSyncMarkSyncedView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = SageMarkSyncedSerializer

    @extend_schema(
        tags=["STORES"], request=SageMarkSyncedSerializer,
        responses={200: SageSyncDetailSerializer, 409: SageSyncErrorSerializer},
    )
    def post(self, request, pk):
        record = get_object_or_404(SageSyncRecord.objects.only("pk"), pk=pk)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            record = mark_grn_synced(record.pk, request=request, **serializer.validated_data)
        except SageStatusConflict as exc:
            return Response({"detail": str(exc)}, status=409)
        return Response(SageSyncDetailSerializer(record).data)


class SageSyncExportView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager | CanAccessProcurement]
    serializer_class = SageSyncExportSerializer
    content_negotiation_class = ConsumptionContentNegotiation

    @extend_schema(
        tags=["STORES"], parameters=[SageSyncExportSerializer],
        responses={
            (200, "application/json"): inline_serializer(
                name="SageSyncExportPayloads",
                fields={"payloads": serializers.ListField(child=serializers.JSONField())},
            ),
            (200, "text/csv"): OpenApiTypes.BINARY,
        },
    )
    def get(self, request):
        query = self.get_serializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        status = query.validated_data["status"]
        export_format = query.validated_data["format"]
        payloads = list(
            SageSyncRecord.objects.filter(status=status).order_by("pk").values_list("payload", flat=True)
        )
        if export_format == "json":
            response = JsonResponse({"payloads": payloads})
        else:
            response = HttpResponse(content_type="text/csv; charset=utf-8")
            header_fields = (
                "grn_number", "verified_date", "po_number", "supplier_name",
                "supplier_registration_number", "supplier_tax_id", "department", "currency",
            )
            line_fields = (
                "item_name", "catalogue_code", "unit", "ordered_qty", "accepted_qty", "rejected_qty",
                "unit_price", "line_amount",
            )
            totals_fields = ("ordered_qty", "accepted_qty", "rejected_qty", "po_total", "accepted_amount")
            writer = csv.writer(response)
            writer.writerow((*header_fields, *line_fields, *(f"total_{field}" for field in totals_fields)))
            for payload in payloads:
                header = [payload[field] for field in header_fields]
                totals = [payload["totals"][field] for field in totals_fields]
                for line in payload["lines"]:
                    writer.writerow([*header, *(line[field] for field in line_fields), *totals])

        response["Content-Disposition"] = f'attachment; filename="sage-grns.{export_format}"'
        record_audit(
            action=AuditLog.Action.VIEW, module="stores", request=request,
            details="Exported SAGE GRN payloads.",
            changes={"format": export_format, "status": status, "count": len(payloads)},
        )
        return response
