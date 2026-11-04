from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .models import AuditLog, PROCUREMENT_MODULES
from .serializers import AuditLogSerializer

from core.permissions import CanAccessFinance

# -------------------------------------------------------------- Audit logs
class AuditLogBase:
    """Read-only audit trail browsing.

    Open to unauthenticated callers while the frontend integrates. Role
    scoping still applies: a non-administrator signed-in user only sees
    procurement-module entries; administrators see every module.
    """

    permission_classes = [AllowAny]  # Open while frontend integrates; role scoping still applies.
    serializer_class = AuditLogSerializer
    queryset = AuditLog.objects.select_related("actor")

    def _is_admin(self, user):
        return bool(user and user.is_authenticated and (user.is_staff or user.is_superuser))

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        if not self._is_admin(user):
            queryset = queryset.filter(module__in=PROCUREMENT_MODULES)
        params = self.request.query_params

        module = params.get("module")
        if module:
            queryset = queryset.filter(module=module)

        action = params.get("action")
        if action:
            queryset = queryset.filter(action=action)

        object_type = params.get("object_type")
        if object_type:
            queryset = queryset.filter(object_type=object_type)

        object_id = params.get("object_id")
        if object_id:
            queryset = queryset.filter(object_id=object_id)

        actor = params.get("actor")
        if actor:
            queryset = queryset.filter(actor_id=actor)

        search = params.get("search")
        if search:
            queryset = queryset.filter(
                Q(object_repr__icontains=search) | Q(details__icontains=search)
            )

        date_from = params.get("date_from")
        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)

        date_to = params.get("date_to")
        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)

        return queryset


class AuditLogListView(AuditLogBase, GenericAPIView):
    @extend_schema(
        summary="List audit logs",
        parameters=[
            OpenApiParameter("module", str, description="Filter by module."),
            OpenApiParameter("action", str, description="Filter by action."),
            OpenApiParameter("object_type", str, description="Filter by object type."),
            OpenApiParameter("object_id", str, description="Filter by object ID."),
            OpenApiParameter("actor", int, description="Filter by the ID of the user who acted."),
            OpenApiParameter(
                "search", str, description="Search in object representation and details."
            ),
            OpenApiParameter(
                "date_from",
                OpenApiTypes.DATE,
                description="Only entries on or after this date (YYYY-MM-DD).",
            ),
            OpenApiParameter(
                "date_to",
                OpenApiTypes.DATE,
                description="Only entries on or before this date (YYYY-MM-DD).",
            ),
        ],
        responses=AuditLogSerializer(many=True),
        tags=["AUDIT LOGS"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(self.get_serializer(queryset, many=True).data)


class AuditLogDetailView(AuditLogBase, GenericAPIView):
    @extend_schema(
        summary="Get an audit log entry",
        responses=AuditLogSerializer,
        tags=["AUDIT LOGS"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)
    
class FinanceAuditLogListView(AuditLogBase, GenericAPIView):
    permission_classes = [CanAccessFinance]

    def get_queryset(self):
        return super().get_queryset().filter(
            module__in=("finance", "requisitions")
        )

    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(self.get_serializer(queryset, many=True).data)    
    