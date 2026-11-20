from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from core.permissions import CanAccessProcurement

from .models import SageSyncRecord
from .sage import SageNotConfigured, SageStatusConflict, attempt_grn_sync, mark_grn_synced
from .sage_serializers import SageMarkSyncedSerializer, SageSyncDetailSerializer, SageSyncErrorSerializer, SageSyncFilterSerializer, SageSyncRecordSerializer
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
