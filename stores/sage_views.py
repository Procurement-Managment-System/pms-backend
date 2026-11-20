from drf_spectacular.utils import extend_schema
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from core.permissions import CanAccessProcurement

from .models import SageSyncRecord
from .sage_serializers import SageSyncFilterSerializer, SageSyncRecordSerializer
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
