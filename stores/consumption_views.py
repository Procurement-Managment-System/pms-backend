from drf_spectacular.utils import OpenApiResponse, OpenApiTypes, extend_schema
from rest_framework.generics import GenericAPIView
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.response import Response

from core.permissions import CanAccessProcurement
from reports.models import ReportType
from reports.serializers import ConsumptionRequestSerializer, ConsumptionResponseSerializer
from reports.views import export_report_response, save_report_run

from .views import IsReceivingStoreManager


class ConsumptionContentNegotiation(DefaultContentNegotiation):
    def filter_renderers(self, renderers, format):
        # Here the format query parameter chooses a report file, not a DRF renderer.
        return renderers


class ConsumptionReportView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager | CanAccessProcurement]
    serializer_class = ConsumptionResponseSerializer
    content_negotiation_class = ConsumptionContentNegotiation

    @extend_schema(
        tags=["STORES"], parameters=[ConsumptionRequestSerializer],
        responses={
            (200, "application/json"): ConsumptionResponseSerializer,
            (200, "text/csv"): OpenApiResponse(OpenApiTypes.BINARY, description="CSV export"),
        },
    )
    def get(self, request):
        serializer = ConsumptionRequestSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        filters = serializer.validated_data.copy()
        export_format = filters.pop("format", None)
        report = save_report_run(request, ReportType.CONSUMPTION, filters, request.user)
        if export_format:
            return export_report_response(request, report, export_format)
        return Response(self.get_serializer({"id": report.pk, **report.summary}).data)
