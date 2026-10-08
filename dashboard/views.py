from django.shortcuts import render
from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from .permissions import IsSystemAdmin
from .serializers import DashboardSerializer
from .services import build_dashboard


# Create your views here.
class AdminDashboardSummaryView(APIView):
    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["Admin Dashboard"],
        summary="Admin dashboard summary",
        responses=DashboardSerializer,
    )
    def get(self, request):
        return Response(build_dashboard())