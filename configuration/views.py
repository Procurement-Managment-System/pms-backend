from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.authentication import SessionAuthentication
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.services import audited_create, audited_delete, audited_update
from core.permissions import (
    acts_as_admin,
    CanAccessProcurement,
    IsAdminOrReadOnly,
    IsInternalUser,
    IsNotStoreManager,
    IsStrictSystemAdmin,
    IsSystemAdmin,
)
from requisitions.models import Requisition

from .models import (
    EscalationRule,
    FinancialPeriod,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
    ConfigurationChange,
    RetentionPolicy,
)
from .serializers import (
    EscalationRuleSerializer,
    FinancialPeriodSerializer,
    ProcurementRuleSerializer,
    SystemSettingSerializer,
    WorkflowRouteSerializer,
    WorkflowRouteStageSerializer,
    ConfigurationChangeSerializer,
    ConfigurationReviewSerializer,
    RouteSimulationSerializer,
    NotificationPreviewSerializer,
    RetentionPolicySerializer,
    ArchivedRequisitionSerializer,
    RequisitionArchiveEligibilitySerializer,
    RequisitionArchiveRequestSerializer,
)
from .services import (
    organisation_today,
    active_retention_policy,
    archive_requisition,
    attach_archive_evaluation,
    configuration_overview,
    evaluate_requisition_archive,
    restore_requisition,
    workspace_data,
    review_configuration_change,
    simulate_route,
)

MODULE = "configuration"

IS_ACTIVE = OpenApiParameter(
    "is_active", bool, description="Filter by active status (true or false)."
)


# ------------------------------------------------- Financial periods
class FinancialPeriodListCreateView(GenericAPIView):
    queryset = FinancialPeriod.objects.select_related("parent")
    serializer_class = FinancialPeriodSerializer
    permission_classes = [
        IsAdminOrReadOnly
    ]

    def get_queryset(self):
        queryset = self.queryset.order_by("start_date", "code")
        year = self.request.query_params.get("year")
        if year:
            queryset = queryset.filter(start_date__year=year)
        status = self.request.query_params.get("status")
        if status:
            today = organisation_today()
            queryset = queryset.filter(start_date__lte="9999-12-31")
            if status == "active":
                queryset = queryset.filter(
                    start_date__lte=today, end_date__gte=today
                )
                queryset = queryset.exclude(is_closed=True)
            elif status == "closed":
                queryset = queryset.filter(is_closed=True) | queryset.filter(
                    end_date__lt=today
                )
            elif status == "upcoming":
                queryset = queryset.filter(start_date__gt=today)
        kind = self.request.query_params.get("kind")
        if kind:
            queryset = queryset.filter(kind=kind)
        search = self.request.query_params.get("search")
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) | Q(code__icontains=search)
            )
        return queryset

    @extend_schema(
        summary="List financial periods",
        parameters=[
            OpenApiParameter(
                "year", int, description="Filter by financial year start date year."
            ),
            OpenApiParameter(
                "status",
                str,
                description="Filter by status: active, closed, or upcoming.",
            ),
            OpenApiParameter(
                "kind", str, description="Filter by financial period kind."
            ),
            OpenApiParameter("search", str, description="Search in name or code."),
        ],
        responses=FinancialPeriodSerializer(many=True),
        tags=["FINANCIAL PERIODS"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(
                self.get_serializer(page, many=True).data
            )
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create a financial period",
        request=FinancialPeriodSerializer,
        responses={201: FinancialPeriodSerializer},
        tags=["FINANCIAL PERIODS"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_create(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class FinancialPeriodDetailView(GenericAPIView):
    queryset = FinancialPeriod.objects.select_related("parent")
    serializer_class = FinancialPeriodSerializer
    permission_classes = [
        IsAdminOrReadOnly
    ]

    @extend_schema(
        summary="Get a financial period",
        responses=FinancialPeriodSerializer,
        tags=["FINANCIAL PERIODS"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Update a financial period",
        request=FinancialPeriodSerializer,
        responses=FinancialPeriodSerializer,
        tags=["FINANCIAL PERIODS"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_update(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete a financial period",
        responses={204: None},
        tags=["FINANCIAL PERIODS"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        if (
            instance.kind == FinancialPeriod.Kind.FINANCIAL_YEAR
            and instance.terms.exists()
        ):
            return Response(
                {"detail": "Financial years with terms cannot be deleted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------- System settings
class SystemSettingBase:
    queryset = SystemSetting.objects.select_related("updated_by")
    serializer_class = SystemSettingSerializer
    permission_classes = [
        IsAdminOrReadOnly
    ]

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
                "is_editable",
                bool,
                description="Filter by editable status (true or false).",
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
            return self.get_paginated_response(
                self.get_serializer(page, many=True).data
            )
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


# ------------------------------------------------------- Retention policies
class RetentionPolicyBase(GenericAPIView):
    queryset = RetentionPolicy.objects.select_related("created_by", "updated_by")
    serializer_class = RetentionPolicySerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStrictSystemAdmin]
    pagination_class = None


class RetentionPolicyListCreateView(RetentionPolicyBase):
    @extend_schema(
        operation_id="retention_policy_list",
        summary="List retention policies",
        responses={
            200: RetentionPolicySerializer(many=True),
            403: OpenApiTypes.OBJECT,
        },
        tags=["ARCHIVING"],
    )
    def get(self, request):
        return Response(self.get_serializer(self.get_queryset(), many=True).data)

    @extend_schema(
        operation_id="retention_policy_create",
        summary="Create the requisition retention policy",
        description=(
            "Creates the retention period for requisitions and their linked "
            "approval and delivery records. Only System Admins can manage this policy."
        ),
        request=RetentionPolicySerializer,
        responses={
            201: RetentionPolicySerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            409: OpenApiTypes.OBJECT,
        },
        tags=["ARCHIVING"],
    )
    @transaction.atomic
    def post(self, request):
        if RetentionPolicy.objects.filter(
            record_type=RetentionPolicy.RecordType.REQUISITION
        ).exists():
            return Response(
                {"detail": "A requisition retention policy already exists; update it instead."},
                status=status.HTTP_409_CONFLICT,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        policy = audited_create(
            serializer,
            request,
            MODULE,
            created_by=request.user,
            updated_by=request.user,
        )
        return Response(
            self.get_serializer(policy).data, status=status.HTTP_201_CREATED
        )


class RetentionPolicyDetailView(RetentionPolicyBase):
    def get_object(self, pk):
        return get_object_or_404(self.get_queryset(), pk=pk)

    @extend_schema(
        operation_id="retention_policy_retrieve",
        summary="Retrieve a retention policy",
        responses={
            200: RetentionPolicySerializer,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
        tags=["ARCHIVING"],
    )
    def get(self, request, pk):
        return Response(self.get_serializer(self.get_object(pk)).data)

    @extend_schema(
        operation_id="retention_policy_update",
        summary="Update a retention policy",
        request=RetentionPolicySerializer,
        responses={
            200: RetentionPolicySerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
        tags=["ARCHIVING"],
    )
    @transaction.atomic
    def patch(self, request, pk):
        policy = self.get_object(pk)
        serializer = self.get_serializer(policy, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        policy = audited_update(
            serializer, request, MODULE, updated_by=request.user
        )
        return Response(self.get_serializer(policy).data)

    @extend_schema(
        operation_id="retention_policy_destroy",
        summary="Delete a retention policy",
        description="Deleting a policy stops future eligibility checks for its record type.",
        responses={204: None, 403: OpenApiTypes.OBJECT, 404: OpenApiTypes.OBJECT},
        tags=["ARCHIVING"],
    )
    @transaction.atomic
    def delete(self, request, pk):
        policy = self.get_object(pk)
        audited_delete(policy, request, MODULE)
        return Response(status=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------- Archive and restore
class ArchiveRequisitionBase(GenericAPIView):
    queryset = Requisition.objects.select_related(
        "requester", "department", "archived_by"
    )
    serializer_class = ArchivedRequisitionSerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStrictSystemAdmin]

    def get_queryset(self):
        queryset = super().get_queryset()
        search = self.request.query_params.get("search", "").strip()
        if search:
            queryset = queryset.filter(title__icontains=search)
        status_filter = self.request.query_params.get("status", "").strip()
        if status_filter:
            queryset = queryset.filter(status=status_filter.upper())
        legal_hold = self.request.query_params.get("is_legal_hold")
        if legal_hold is not None:
            queryset = queryset.filter(
                is_legal_hold=legal_hold.strip().lower() == "true"
            )
        archived_view = self.request.path.endswith("/restore/")
        return queryset


class ArchiveRequisitionListView(ArchiveRequisitionBase):
    @extend_schema(
        operation_id="archive_requisition_list",
        summary="List archived requisitions",
        parameters=[
            OpenApiParameter("search", str, description="Search in the title."),
            OpenApiParameter("status", str, description="Filter by requisition status."),
            OpenApiParameter(
                "is_legal_hold",
                bool,
                description="Filter legally held records (true or false).",
            ),
        ],
        responses={200: ArchivedRequisitionSerializer(many=True)},
        tags=["ARCHIVING"],
    )
    def get(self, request):
        queryset = self.get_queryset().filter(archived_at__isnull=False)
        queryset = queryset.order_by("-archived_at", "-pk")
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(
                self.get_serializer(page, many=True).data
            )
        return Response(self.get_serializer(queryset, many=True).data)


class ArchiveEligibleRequisitionListView(ArchiveRequisitionBase):
    serializer_class = RequisitionArchiveEligibilitySerializer

    @extend_schema(
        operation_id="archive_requisition_eligible_list",
        summary="List requisitions that can be archived",
        description=(
            "Applies the active retention policy, legal-hold flag, workflow "
            "status and payment state to show which records may be archived."
        ),
        parameters=[
            OpenApiParameter("search", str, description="Search in the title."),
            OpenApiParameter("status", str, description="Filter by requisition status."),
            OpenApiParameter(
                "include_ineligible",
                bool,
                description="Include records with the reasons they are blocked.",
            ),
        ],
        responses={200: RequisitionArchiveEligibilitySerializer(many=True)},
        tags=["ARCHIVING"],
    )
    def get(self, request):
        include_ineligible = (
            request.query_params.get("include_ineligible", "").strip().lower()
            == "true"
        )
        records = []
        policy = active_retention_policy()
        queryset = self.get_queryset().filter(archived_at__isnull=True)
        status_filter = request.query_params.get("status", "").strip()
        if status_filter:
            queryset = queryset.filter(status=status_filter.upper())
        for requisition in queryset:
            evaluation = evaluate_requisition_archive(requisition, policy=policy)
            if evaluation["eligible"] or include_ineligible:
                records.append(
                    attach_archive_evaluation(requisition, evaluation)
                )
        records.sort(key=lambda record: record.updated_at)
        page = self.paginate_queryset(records)
        if page is not None:
            return self.get_paginated_response(
                self.get_serializer(page, many=True).data
            )
        return Response(self.get_serializer(records, many=True).data)


class ArchiveRequisitionDetailView(ArchiveRequisitionBase):
    serializer_class = RequisitionArchiveEligibilitySerializer

    def get_object(self, pk):
        return get_object_or_404(self.get_queryset(), pk=pk)

    @extend_schema(
        operation_id="archive_requisition_retrieve",
        summary="Inspect a requisition's archive eligibility",
        responses={
            200: RequisitionArchiveEligibilitySerializer,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
        tags=["ARCHIVING"],
    )
    def get(self, request, pk):
        requisition = self.get_object(pk)
        attach_archive_evaluation(
            requisition, evaluate_requisition_archive(requisition)
        )
        return Response(self.get_serializer(requisition).data)


class ArchiveRequisitionView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStrictSystemAdmin]
    serializer_class = RequisitionArchiveRequestSerializer

    @extend_schema(
        operation_id="archive_requisition",
        summary="Archive an eligible requisition",
        description=(
            "Soft-archives a closed, fully paid requisition when its retention "
            "period has passed. Linked approval, delivery, attachment and "
            "payment records are preserved and the action is audit-logged."
        ),
        request=RequisitionArchiveRequestSerializer,
        responses={
            200: ArchivedRequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
        tags=["ARCHIVING"],
    )
    def post(self, request, pk):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        requisition = archive_requisition(
            pk, request, serializer.validated_data.get("reason", "")
        )
        return Response(ArchivedRequisitionSerializer(requisition).data)


class RestoreRequisitionView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStrictSystemAdmin]
    serializer_class = ArchivedRequisitionSerializer

    @extend_schema(
        operation_id="restore_requisition",
        summary="Restore an archived requisition",
        responses={
            200: ArchivedRequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
        tags=["ARCHIVING"],
    )
    def post(self, request, pk):
        requisition = restore_requisition(pk, request)
        return Response(ArchivedRequisitionSerializer(requisition).data)


class ArchiveDocumentListView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStrictSystemAdmin]
    pagination_class = None

    def get(self, request):
        from .archive_registry import candidate_records
        include_blocked = request.query_params.get("include_blocked", "true").lower() == "true"
        archived = request.query_params.get("archived")
        rows = candidate_records(include_blocked=include_blocked)
        if archived is not None:
            expected = archived.lower() == "true"
            rows = [row for row in rows if row["is_archived"] == expected]
        record_type = request.query_params.get("record_type")
        if record_type:
            rows = [row for row in rows if row["record_type"] == record_type]
        search = request.query_params.get("search", "").strip().casefold()
        if search:
            rows = [row for row in rows if search in row["title"].casefold() or search in row["original_name"].casefold() or search in row["owner"].casefold()]
        return Response(rows)


class ArchiveDocumentActionView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStrictSystemAdmin]

    def post(self, request, pk, action):
        from .archive_registry import archive_document, restore_document
        if action == "archive":
            serializer = RequisitionArchiveRequestSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            entry = archive_document(pk, request.user, serializer.validated_data.get("reason", ""))
        else:
            entry = restore_document(pk, request.user)
        return Response({"id": entry.pk, "archived_at": entry.archived_at, "original_name": entry.original_name})


# ------------------------------------------------------ Procurement rules
class ProcurementRuleBase:
    queryset = ProcurementRule.objects.all()
    serializer_class = ProcurementRuleSerializer
    permission_classes = [
        IsAdminOrReadOnly
    ]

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
            return self.get_paginated_response(
                self.get_serializer(page, many=True).data
            )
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
    permission_classes = [
        IsAdminOrReadOnly
    ]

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
            return self.get_paginated_response(
                self.get_serializer(page, many=True).data
            )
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
    @transaction.atomic
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        if serializer.validated_data.get('is_active') is False and Requisition.objects.filter(workflow_route=instance, status=Requisition.Status.SUBMITTED).exists():
            raise ValidationError({'is_active': 'This route has requests in progress. Create a new route for future requests.'})
        if Requisition.objects.filter(workflow_route=instance, status=Requisition.Status.SUBMITTED).exists() and any(field in serializer.validated_data and serializer.validated_data[field] != getattr(instance, field) for field in ('is_emergency_path', 'is_exception_path')):
            raise ValidationError({'detail': 'A route with requests in progress cannot change its emergency or exception type.'})
        audited_update(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete a workflow route",
        responses={204: None},
        tags=["WORKFLOW ROUTES"],
    )
    @transaction.atomic
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
        if Requisition.objects.filter(workflow_route=instance, status=Requisition.Status.SUBMITTED).exists():
            raise ValidationError({'detail': 'This route has requests in progress and cannot be deleted.'})
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------- Workflow route stages
class WorkflowRouteStageBase:
    queryset = WorkflowRouteStage.objects.select_related("route", "approval_level")
    serializer_class = WorkflowRouteStageSerializer
    permission_classes = [
        IsAdminOrReadOnly
    ]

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
            return self.get_paginated_response(
                self.get_serializer(page, many=True).data
            )
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create a workflow route stage",
        request=WorkflowRouteStageSerializer,
        responses={201: WorkflowRouteStageSerializer},
        tags=["WORKFLOW ROUTE STAGES"],
    )
    @transaction.atomic
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        route = WorkflowRoute.objects.select_for_update().get(pk=serializer.validated_data['route'].pk)
        if Requisition.objects.filter(workflow_route=route, status=Requisition.Status.SUBMITTED).exists():
            raise ValidationError({'route': 'This route has requests in progress. Create a new route for future requests.'})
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
    @transaction.atomic
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        target = serializer.validated_data.get('route', instance.route)
        list(WorkflowRoute.objects.select_for_update().filter(pk__in=[instance.route_id, target.pk]).order_by('pk'))
        if Requisition.objects.filter(workflow_route_id__in=[instance.route_id, target.pk], status=Requisition.Status.SUBMITTED).exists():
            raise ValidationError({'route': 'This route has requests in progress. Create a new route for future requests.'})
        audited_update(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete a workflow route stage",
        responses={204: None},
        tags=["WORKFLOW ROUTE STAGES"],
    )
    @transaction.atomic
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        WorkflowRoute.objects.select_for_update().get(pk=instance.route_id)
        if Requisition.objects.filter(workflow_route_id=instance.route_id, status=Requisition.Status.SUBMITTED).exists():
            raise ValidationError({'route': 'This route has requests in progress. Create a new route for future requests.'})
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------- Escalation rules
class EscalationRuleBase:
    queryset = EscalationRule.objects.select_related("route", "approval_level")
    serializer_class = EscalationRuleSerializer
    permission_classes = [
        IsAdminOrReadOnly
    ]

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
            return self.get_paginated_response(
                self.get_serializer(page, many=True).data
            )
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

    permission_classes = [
        IsSystemAdmin
    ]

    @extend_schema(
        summary="Procurement configuration overview",
        responses=OpenApiTypes.OBJECT,
        tags=["PROCUREMENT CONFIGURATION"],
    )
    def get(self, request):
        return Response(configuration_overview())


class ConfigurationActorMixin:
    """Attribute configuration changes only to the actual authenticated account."""

    def actor(self, request):
        user = request.user
        if not user or not user.is_authenticated or not user.is_active:
            raise ValidationError(
                "Sign in to record who added or edited this configuration."
            )
        request.user = user
        return user


class DocumentTemplateUploadView(ConfigurationActorMixin, GenericAPIView):
    permission_classes = [IsSystemAdmin]
    serializer_class = ConfigurationChangeSerializer

    def get(self, request):
        from .document_templates import FIELDS

        return Response({"fields": FIELDS, "maximum_size": 10 * 1024 * 1024})

    def post(self, request):
        import json
        from pathlib import Path
        from .document_templates import inspect_template
        from .models import DocumentTemplateFile

        actor = self.actor(request)
        try:
            payload = json.loads(request.data.get("proposal", "{}"))
        except (ValueError, TypeError):
            raise ValidationError({"proposal": "Supply template details."})
        if not isinstance(payload, dict) or not isinstance(payload.get("record"), dict):
            raise ValidationError({"proposal": "Supply template details."})
        payload["tab"] = "Document templates"
        record = payload["record"]
        details = record.setdefault("details", {})
        if not isinstance(details, dict):
            raise ValidationError({"details": "Supply template details."})
        if details.get("document_type") not in {
            "purchase_order",
            "receipt",
            "contract",
        }:
            raise ValidationError(
                {"document_type": "Choose purchase order, receipt or contract."}
            )
        upload = request.FILES.get("file")
        if not upload and not details.get("file_id"):
            raise ValidationError({"file": "Upload a Word or PDF template."})
        fields = inspect_template(upload, details["document_type"]) if upload else None
        asset = None
        try:
            with transaction.atomic():
                if upload:
                    asset = DocumentTemplateFile.objects.create(
                        file=upload,
                        original_name=Path(upload.name).name[:255],
                        fields=fields,
                        uploaded_by=actor,
                    )
                    details.update(
                        file_id=asset.pk, filename=asset.original_name, fields=fields
                    )
                else:
                    previous = get_object_or_404(
                        DocumentTemplateFile, pk=details["file_id"]
                    )
                    details.update(
                        filename=previous.original_name, fields=previous.fields
                    )
                details["effective_from"] = payload.get("effective", "")
                serializer = self.get_serializer(data=payload)
                serializer.is_valid(raise_exception=True)
                change = audited_create(serializer, request, MODULE, proposed_by=actor)
                serializer.instance = review_configuration_change(
                    change.pk, "submit", request
                )
        except Exception:
            if asset:
                asset.file.delete(save=False)
            raise
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class DocumentTemplateDownloadView(ConfigurationActorMixin, APIView):
    permission_classes = [IsSystemAdmin]

    def get(self, request, pk):
        from django.http import FileResponse
        from .models import DocumentTemplateFile

        self.actor(request)
        asset = get_object_or_404(DocumentTemplateFile, pk=pk)
        return FileResponse(
            asset.file.open("rb"),
            as_attachment=True,
            filename=asset.original_name,
            headers={"Cache-Control": "no-store"},
        )


class DocumentTemplateGenerateView(ConfigurationActorMixin, APIView):
    """Generate from persisted orders/deliveries, without accepting replacement commercial values."""

    permission_classes = [CanAccessProcurement]

    def get(self, request):
        from requisitions.models import PurchaseOrder

        self.actor(request)
        orders = PurchaseOrder.objects.filter(
            requisition__archived_at__isnull=True
        ).order_by("-pk")[:200]
        return Response(
            [
                {
                    "id": order.pk,
                    "name": f"{order.reference} — {order.requisition_title}",
                }
                for order in orders
            ]
        )

    def post(self, request):
        from django.http import HttpResponse
        from rest_framework import serializers
        from requisitions.models import PurchaseOrder
        from deliveries.models import Delivery
        from .document_templates import approved_order_document

        self.actor(request)
        order_id = serializers.IntegerField(min_value=1).run_validation(
            request.data.get("order")
        )
        kind = serializers.ChoiceField(
            choices=["purchase_order", "receipt", "contract"]
        ).run_validation(request.data.get("document_type"))
        order = get_object_or_404(
            PurchaseOrder.objects.select_related("requisition__department"),
            pk=order_id,
            requisition__archived_at__isnull=True,
        )
        delivery = None
        if kind == "receipt":
            delivery = (
                Delivery.objects.select_related("recorded_by")
                .filter(requisition=order.requisition)
                .first()
            )
            if not delivery:
                raise ValidationError(
                    {"order": "Record the delivery before generating a receipt."}
                )
        document = approved_order_document(order, kind, delivery)
        if not document:
            raise ValidationError(
                {"template": "No active, approved template applies to this order."}
            )
        content, content_type, extension = document
        response = HttpResponse(
            content, content_type=content_type, headers={"Cache-Control": "no-store"}
        )
        response["Content-Disposition"] = (
            f'attachment; filename="{kind}-{order.reference}{extension}"'
        )
        return response


class ConfigurationCodeView(APIView):
    permission_classes = [IsInternalUser, IsNotStoreManager]

    def get(self, request):
        from rest_framework import serializers
        from core.record_codes import CODE_MODELS, preview_record_code
        kind = serializers.ChoiceField(choices=list(CODE_MODELS)).run_validation(request.query_params.get("kind"))
        return Response({"code": preview_record_code(kind)}, headers={"Cache-Control": "no-store"})

    def post(self, request):
        from rest_framework import serializers
        from core.record_codes import CODE_MODELS, reserve_record_code
        if not isinstance(request.data, dict):
            raise serializers.ValidationError({"kind": "Choose a record type."})
        kind = serializers.ChoiceField(choices=list(CODE_MODELS)).run_validation(request.data.get("kind"))
        return Response({"code": reserve_record_code(kind)}, status=status.HTTP_201_CREATED)


class ConfigurationWorkspaceView(APIView):
    permission_classes = [IsSystemAdmin]

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses=OpenApiTypes.OBJECT)
    def get(self, request):
        year_id = request.query_params.get("financial_year")
        if year_id and not year_id.isdigit():
            raise ValidationError(
                {"financial_year": "Use a financial year identifier."}
            )
        actor = request.user
        return Response(workspace_data(int(year_id) if year_id else None, actor))


class ConfigurationChangeListView(ConfigurationActorMixin, GenericAPIView):
    permission_classes = [IsInternalUser, IsNotStoreManager]
    serializer_class = ConfigurationChangeSerializer
    queryset = ConfigurationChange.objects.select_related("proposed_by", "reviewed_by")

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsSystemAdmin()]
        return [IsInternalUser(), IsNotStoreManager()]

    @extend_schema(
        tags=["PROCUREMENT CONFIGURATION"],
        responses=ConfigurationChangeSerializer(many=True),
    )
    def get(self, request):
        actor = self.actor(request)
        queryset = self.get_queryset()
        if request.query_params.get("assigned") == "true" or not acts_as_admin(actor):
            from .services import can_review_configuration
            covered_ids = [change.pk for change in queryset.filter(status='Pending review') if can_review_configuration(change, actor)]
            # Catalogue assignments are live Finance eligibility, not a
            # historical M2M entry retained after role revocation.
            from catalogue.services import is_finance
            ordinary = ~Q(tab="Catalogue & categories") & (Q(required_reviewers=actor) | Q(reviewed_by=actor))
            catalogue_history = Q(tab="Catalogue & categories", reviewed_by=actor) if is_finance(actor) else Q(pk__in=[])
            queryset = queryset.filter(ordinary | Q(pk__in=covered_ids) | catalogue_history).distinct()
            if request.query_params.get("include_reviewed") != "true":
                queryset = queryset.exclude(approvals=actor)
        if request.query_params.get("kind") == "School":
            queryset = queryset.filter(tab="Schools & departments", record__kind="School")
        if request.query_params.get("status"):
            queryset = queryset.filter(status=request.query_params["status"])
        page = self.paginate_queryset(queryset)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    @extend_schema(
        tags=["PROCUREMENT CONFIGURATION"],
        responses={201: ConfigurationChangeSerializer},
    )
    def post(self, request):
        actor = self.actor(request)
        with transaction.atomic():
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            change = audited_create(serializer, request, MODULE, proposed_by=actor)
            serializer.instance = review_configuration_change(change.pk, "submit", request)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ConfigurationChangeDetailView(ConfigurationActorMixin, GenericAPIView):
    permission_classes = [IsSystemAdmin]
    serializer_class = ConfigurationChangeSerializer
    queryset = ConfigurationChange.objects.select_related("proposed_by", "reviewed_by")

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"])
    def patch(self, request, pk):
        self.actor(request)
        with transaction.atomic():
            instance = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
            if instance.proposed_by_id != request.user.pk:
                raise PermissionDenied("Only the proposer can edit a draft.")
            serializer = self.get_serializer(instance, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            change = audited_update(serializer, request, MODULE)
            serializer.instance = review_configuration_change(change.pk, "submit", request)
        return Response(serializer.data)

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses={204: None})
    def delete(self, request, pk):
        self.actor(request)
        with transaction.atomic():
            instance = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
            if (
                instance.proposed_by_id != request.user.pk
                or instance.status != ConfigurationChange.Status.DRAFT
            ):
                raise PermissionDenied("Only the proposer can discard a draft.")
            audited_delete(instance, request, MODULE)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ConfigurationChangeReviewView(ConfigurationActorMixin, GenericAPIView):
    permission_classes = [IsInternalUser, IsNotStoreManager]
    serializer_class = ConfigurationReviewSerializer

    @extend_schema(
        tags=["PROCUREMENT CONFIGURATION"], responses=ConfigurationChangeSerializer
    )
    def post(self, request, pk):
        self.actor(request)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            change = review_configuration_change(
                pk,
                serializer.validated_data["action"],
                request,
                serializer.validated_data.get("note", ""),
            )
        except IntegrityError:
            raise ValidationError(
                "Another change conflicts with this proposal. Reload the workspace before retrying."
            )
        return Response(ConfigurationChangeSerializer(change, context={"request": request}).data)


class ConfigurationRouteSimulationView(GenericAPIView):
    permission_classes = [IsSystemAdmin]
    serializer_class = RouteSimulationSerializer

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses=OpenApiTypes.OBJECT)
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(simulate_route({**serializer.validated_data, 'actor': request.user}))


class ConfigurationNotificationPreviewView(ConfigurationActorMixin, GenericAPIView):
    permission_classes = [IsSystemAdmin]
    serializer_class = NotificationPreviewSerializer

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses=OpenApiTypes.OBJECT)
    def get(self, request):
        self.actor(request)
        from notifications.models import Notification

        messages = Notification.objects.filter(
            recipient=request.user, related_type="configuration.preview"
        )[:50]
        return Response(
            [
                {
                    "id": str(message.pk),
                    "subject": message.title,
                    "body": message.message,
                }
                for message in messages
            ]
        )

    @extend_schema(tags=["PROCUREMENT CONFIGURATION"], responses=OpenApiTypes.OBJECT)
    def post(self, request):
        self.actor(request)
        import re
        from notifications.models import Notification

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        missing = set()

        def substitute(match):
            key = match.group(1) or match.group(2)
            if key not in data["context"]:
                missing.add(key)
            return data["context"].get(key, match.group(0))

        pattern = r"\{\{([a-zA-Z_][a-zA-Z0-9_]*)\}\}|\{([a-zA-Z_][a-zA-Z0-9_]*)\}"
        subject = re.sub(pattern, substitute, data["subject"])
        body = re.sub(pattern, substitute, data["body"])
        if data["send"]:
            if missing:
                raise ValidationError(
                    {"context": "Provide values for: " + ", ".join(sorted(missing))}
                )
            message = Notification.objects.create(
                recipient=request.user,
                title=subject or "Configuration template test",
                message=body,
                related_type="configuration.preview",
            )
            return Response(
                {
                    "id": str(message.pk),
                    "subject": subject,
                    "body": body,
                    "missing": [],
                },
                status=201,
            )
        return Response({"subject": subject, "body": body, "missing": sorted(missing)})
