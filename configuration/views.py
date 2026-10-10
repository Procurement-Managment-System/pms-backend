from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from audit.mixins import AuditedViewSetMixin
from core.permissions import IsAdminOrReadOnly, IsSystemAdmin

from .models import (
    EscalationRule,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
)
from .serializers import (
    EscalationRuleSerializer,
    ProcurementRuleSerializer,
    SystemSettingSerializer,
    WorkflowRouteSerializer,
    WorkflowRouteStageSerializer,
)
from .services import configuration_overview


class SystemSettingViewSet(AuditedViewSetMixin, ModelViewSet):
    queryset = SystemSetting.objects.select_related("updated_by")
    serializer_class = SystemSettingSerializer
    permission_classes = [IsAdminOrReadOnly]
    audit_module = "configuration"
    audit_notify = True

    def audit_save_kwargs(self):
        user = self.request.user
        return {"updated_by": user if user.is_authenticated else None}

    def get_queryset(self):
        queryset = super().get_queryset()
        group = self.request.query_params.get("group")
        if group:
            queryset = queryset.filter(group=group)
        editable = self.request.query_params.get("is_editable")
        if editable is not None:
            queryset = queryset.filter(is_editable=editable.lower() == "true")
        search = self.request.query_params.get("search")
        if search:
            from django.db.models import Q

            queryset = queryset.filter(
                Q(key__icontains=search)
                | Q(label__icontains=search)
                | Q(description__icontains=search)
            )
        return queryset


class ProcurementRuleViewSet(AuditedViewSetMixin, ModelViewSet):
    queryset = ProcurementRule.objects.all()
    serializer_class = ProcurementRuleSerializer
    permission_classes = [IsAdminOrReadOnly]
    audit_module = "configuration"
    audit_notify = True

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        method = self.request.query_params.get("procurement_method")
        if method:
            queryset = queryset.filter(procurement_method=method)
        return queryset


class WorkflowRouteViewSet(AuditedViewSetMixin, ModelViewSet):
    queryset = WorkflowRoute.objects.prefetch_related("stages__approval_level")
    serializer_class = WorkflowRouteSerializer
    permission_classes = [IsAdminOrReadOnly]
    audit_module = "configuration"
    audit_notify = True

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        requisition_type = self.request.query_params.get("requisition_type")
        if requisition_type:
            queryset = queryset.filter(requisition_type=requisition_type)
        return queryset


class WorkflowRouteStageViewSet(AuditedViewSetMixin, ModelViewSet):
    queryset = WorkflowRouteStage.objects.select_related("route", "approval_level")
    serializer_class = WorkflowRouteStageSerializer
    permission_classes = [IsAdminOrReadOnly]
    audit_module = "configuration"
    audit_notify = True

    def get_queryset(self):
        queryset = super().get_queryset()
        route = self.request.query_params.get("route")
        if route:
            queryset = queryset.filter(route_id=route)
        return queryset


class EscalationRuleViewSet(AuditedViewSetMixin, ModelViewSet):
    queryset = EscalationRule.objects.select_related("route", "approval_level")
    serializer_class = EscalationRuleSerializer
    permission_classes = [IsAdminOrReadOnly]
    audit_module = "configuration"
    audit_notify = True

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        return queryset


class ConfigurationOverviewView(APIView):
    """Single read endpoint returning the configured procurement environment."""

    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["Procurement Configuration"],
        summary="Procurement configuration overview",
    )
    def get(self, request):
        return Response(configuration_overview())
