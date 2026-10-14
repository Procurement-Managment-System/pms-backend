from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from .permissions import IsSystemAdmin
from .serializers import DashboardFilterSerializer, DashboardSerializer
from .services import build_dashboard


class AdminDashboardSummaryView(APIView):
    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["ADMIN DASHBOARD"],
        summary="Admin dashboard summary",
        parameters=[DashboardFilterSerializer],
        responses=DashboardSerializer,
    )
    def get(self, request):
        serializer = DashboardFilterSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        return Response(build_dashboard(serializer.validated_data))