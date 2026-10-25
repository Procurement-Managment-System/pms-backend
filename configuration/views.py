from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.authentication import SessionAuthentication, BasicAuthentication
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.services import audited_create, audited_delete, audited_update
from core.permissions import IsAdminOrReadOnly, IsSystemAdmin

from .models import (
    EscalationRule,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
    ConfigurationChange,
)
from .serializers import (
    EscalationRuleSerializer,
    ProcurementRuleSerializer,
    SystemSettingSerializer,
    WorkflowRouteSerializer,
    WorkflowRouteStageSerializer,
    ConfigurationChangeSerializer,
    ConfigurationReviewSerializer,
    RouteSimulationSerializer,
)
from .services import configuration_overview, workspace_data, review_configuration_change, simulate_route

MODULE = "configuration"

IS_ACTIVE = OpenApiParameter(
    "is_active", bool, description="Filter by active status (true or false)."
)


# ------------------------------------------------------- System settings
class SystemSettingBase:
    queryset = SystemSetting.objects.select_related("updated_by")
    serializer_class = SystemSettingSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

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
            queryset = queryset.filter(
                Q(key__icontains=search)
                | Q(label__icontains=search)
                | Q(description__icontains=search)
            )
        return queryset

    def updated_by(self):
        user = self.request.user
        return user if user.is_authenticated else None


class SystemSettingListCreateView(SystemSettingBase, GenericAPIView):
    @extend_schema(
        summary="List system settings",
        parameters=[
            OpenApiParameter("group", str, description="Filter by setting group."),
            OpenApiParameter(
                "is_editable", bool, description="Filter by editable status (true or false)."
            ),
            OpenApiParameter(
                "search", str, description="Search in key, label and description."
            ),
        ],
        responses=SystemSettingSerializer(many=True),
        tags=["SYSTEM SETTINGS"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create a system setting",
        request=SystemSettingSerializer,
        responses={201: SystemSettingSerializer},
        tags=["SYSTEM SETTINGS"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_create(
            serializer, request, MODULE, notify=True, updated_by=self.updated_by()
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class SystemSettingDetailView(SystemSettingBase, GenericAPIView):
    @extend_schema(
        summary="Get a system setting",
        responses=SystemSettingSerializer,
        tags=["SYSTEM SETTINGS"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Update a system setting",
        request=SystemSettingSerializer,
        responses=SystemSettingSerializer,
        tags=["SYSTEM SETTINGS"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_update(
            serializer, request, MODULE, notify=True, updated_by=self.updated_by()
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete a system setting",
        responses={204: None},
        tags=["SYSTEM SETTINGS"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------ Procurement rules
class ProcurementRuleBase:
    queryset = ProcurementRule.objects.all()
    serializer_class = ProcurementRuleSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        method = self.request.query_params.get("procurement_method")
        if method:
            queryset = queryset.filter(procurement_method=method)
        return queryset


class ProcurementRuleListCreateView(ProcurementRuleBase, GenericAPIView):
    @extend_schema(
        summary="List procurement rules",
        parameters=[
            IS_ACTIVE,
            OpenApiParameter(
                "procurement_method", str, description="Filter by procurement method."
            ),
        ],
        responses=ProcurementRuleSerializer(many=True),
        tags=["PROCUREMENT RULES"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create a procurement rule",
        request=ProcurementRuleSerializer,
        responses={201: ProcurementRuleSerializer},
        tags=["PROCUREMENT RULES"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_create(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ProcurementRuleDetailView(ProcurementRuleBase, GenericAPIView):
    @extend_schema(
        summary="Get a procurement rule",
        responses=ProcurementRuleSerializer,
        tags=["PROCUREMENT RULES"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Update a procurement rule",
        request=ProcurementRuleSerializer,
        responses=ProcurementRuleSerializer,
        tags=["PROCUREMENT RULES"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_update(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete a procurement rule",
        responses={204: None},
        tags=["PROCUREMENT RULES"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------- Workflow routes
class WorkflowRouteBase:
    queryset = WorkflowRoute.objects.prefetch_related("stages__approval_level")
    serializer_class = WorkflowRouteSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        requisition_type = self.request.query_params.get("requisition_type")
        if requisition_type:
            queryset = queryset.filter(requisition_type=requisition_type)
        return queryset


class WorkflowRouteListCreateView(WorkflowRouteBase, GenericAPIView):
    @extend_schema(
        summary="List workflow routes",
        parameters=[
            IS_ACTIVE,
            OpenApiParameter(
                "requisition_type", str, description="Filter by requisition type."
            ),
        ],
        responses=WorkflowRouteSerializer(many=True),
        tags=["WORKFLOW ROUTES"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create a workflow route",
        request=WorkflowRouteSerializer,
        responses={201: WorkflowRouteSerializer},
        tags=["WORKFLOW ROUTES"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_create(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class WorkflowRouteDetailView(WorkflowRouteBase, GenericAPIView):
    @extend_schema(
        summary="Get a workflow route",
        responses=WorkflowRouteSerializer,
        tags=["WORKFLOW ROUTES"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Update a workflow route",
        request=WorkflowRouteSerializer,
        responses=WorkflowRouteSerializer,
        tags=["WORKFLOW ROUTES"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_update(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete a workflow route",
        responses={204: None},
        tags=["WORKFLOW ROUTES"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------- Workflow route stages
class WorkflowRouteStageBase:
    queryset = WorkflowRouteStage.objects.select_related("route", "approval_level")
    serializer_class = WorkflowRouteStageSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

    def get_queryset(self):
        queryset = super().get_queryset()
        route = self.request.query_params.get("route")
        if route:
            queryset = queryset.filter(route_id=route)
        return queryset


class WorkflowRouteStageListCreateView(WorkflowRouteStageBase, GenericAPIView):
    @extend_schema(
        summary="List workflow route stages",
        parameters=[
            OpenApiParameter("route", int, description="Filter by workflow route ID.")
        ],
        responses=WorkflowRouteStageSerializer(many=True),
        tags=["WORKFLOW ROUTE STAGES"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create a workflow route stage",
        request=WorkflowRouteStageSerializer,
        responses={201: WorkflowRouteStageSerializer},
        tags=["WORKFLOW ROUTE STAGES"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_create(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class WorkflowRouteStageDetailView(WorkflowRouteStageBase, GenericAPIView):
    @extend_schema(
        summary="Get a workflow route stage",
        responses=WorkflowRouteStageSerializer,
        tags=["WORKFLOW ROUTE STAGES"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Update a workflow route stage",
        request=WorkflowRouteStageSerializer,
        responses=WorkflowRouteStageSerializer,
        tags=["WORKFLOW ROUTE STAGES"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_update(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete a workflow route stage",
        responses={204: None},
        tags=["WORKFLOW ROUTE STAGES"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------- Escalation rules
class EscalationRuleBase:
    queryset = EscalationRule.objects.select_related("route", "approval_level")
    serializer_class = EscalationRuleSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        return queryset


class EscalationRuleListCreateView(EscalationRuleBase, GenericAPIView):
    @extend_schema(
        summary="List escalation rules",
        parameters=[IS_ACTIVE],
        responses=EscalationRuleSerializer(many=True),
        tags=["ESCALATION RULES"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create an escalation rule",
        request=EscalationRuleSerializer,
        responses={201: EscalationRuleSerializer},
        tags=["ESCALATION RULES"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_create(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class EscalationRuleDetailView(EscalationRuleBase, GenericAPIView):
    @extend_schema(
        summary="Get an escalation rule",
        responses=EscalationRuleSerializer,
        tags=["ESCALATION RULES"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Update an escalation rule",
        request=EscalationRuleSerializer,
        responses=EscalationRuleSerializer,
        tags=["ESCALATION RULES"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_update(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete an escalation rule",
        responses={204: None},
        tags=["ESCALATION RULES"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------- Overview
class ConfigurationOverviewView(APIView):
    """Single read endpoint returning the configured procurement environment."""

    permission_classes = [AllowAny]  # NOTE: Change to IsSystemAdmin before wider deployment.

    @extend_schema(
        summary="Procurement configuration overview",
        responses=OpenApiTypes.OBJECT,
        tags=["PROCUREMENT CONFIGURATION"],
    )
    def get(self, request):
        return Response(configuration_overview())


class ConfigurationWorkspaceView(APIView):
    authentication_classes = [SessionAuthentication, BasicAuthentication]
    permission_classes = [IsSystemAdmin]

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses=OpenApiTypes.OBJECT)
    def get(self, request):
        year_id = request.query_params.get("financial_year")
        if year_id and not year_id.isdigit():
            raise ValidationError({"financial_year": "Use a financial year identifier."})
        return Response(workspace_data(int(year_id) if year_id else None, request.user))


class ConfigurationChangeListView(GenericAPIView):
    authentication_classes = [SessionAuthentication, BasicAuthentication]
    permission_classes = [IsAuthenticated, IsSystemAdmin]
    serializer_class = ConfigurationChangeSerializer
    queryset = ConfigurationChange.objects.select_related("proposed_by", "reviewed_by")

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses=ConfigurationChangeSerializer(many=True))
    def get(self, request):
        queryset = self.get_queryset()
        if request.query_params.get("status"):
            queryset = queryset.filter(status=request.query_params["status"])
        page = self.paginate_queryset(queryset)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses={201: ConfigurationChangeSerializer})
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            audited_create(serializer, request, MODULE, proposed_by=request.user)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ConfigurationChangeDetailView(GenericAPIView):
    authentication_classes = [SessionAuthentication, BasicAuthentication]
    permission_classes = [IsAuthenticated, IsSystemAdmin]
    serializer_class = ConfigurationChangeSerializer
    queryset = ConfigurationChange.objects.select_related("proposed_by", "reviewed_by")

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"])
    def patch(self, request, pk):
        with transaction.atomic():
            instance = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
            if instance.proposed_by_id != request.user.pk:
                raise PermissionDenied("Only the proposer can edit a draft.")
            serializer = self.get_serializer(instance, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            audited_update(serializer, request, MODULE)
        return Response(serializer.data)

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses={204: None})
    def delete(self, request, pk):
        with transaction.atomic():
            instance = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
            if instance.proposed_by_id != request.user.pk or instance.status != ConfigurationChange.Status.DRAFT:
                raise PermissionDenied("Only the proposer can discard a draft.")
            audited_delete(instance, request, MODULE)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ConfigurationChangeReviewView(GenericAPIView):
    authentication_classes = [SessionAuthentication, BasicAuthentication]
    permission_classes = [IsAuthenticated, IsSystemAdmin]
    serializer_class = ConfigurationReviewSerializer

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses=ConfigurationChangeSerializer)
    def post(self, request, pk):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            change = review_configuration_change(pk, serializer.validated_data["action"], request, serializer.validated_data.get("note", ""))
        except IntegrityError:
            raise ValidationError("Another change conflicts with this proposal. Reload the workspace before retrying.")
        return Response(ConfigurationChangeSerializer(change).data)


class ConfigurationRouteSimulationView(GenericAPIView):
    authentication_classes = [SessionAuthentication, BasicAuthentication]
    permission_classes = [IsSystemAdmin]
    serializer_class = RouteSimulationSerializer

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses=OpenApiTypes.OBJECT)
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(simulate_route(serializer.validated_data))
