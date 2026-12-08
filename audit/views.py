
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.db.models.functions import TruncMonth
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import SAFE_METHODS
from rest_framework.response import Response
from rest_framework.views import APIView

from configuration.services import filter_organisation_dates
from core.permissions import CanAccessAudit, CanAccessFinance, CanAccessProcurement, is_admin, is_auditor

from .finance import filter_requisition_reference, finance_audit_queryset
from .models import AuditLog, PROCUREMENT_MODULES
from .serializers import AuditLogSerializer, FinanceAuditDetailSerializer, FinanceAuditFilterSerializer
from .services import ROLE_FILTER_KEYS, ROLE_KEYS


# -------------------------------------------------------------- Audit logs
AUDITOR_MODULES = {
    "approvals",
    "audit",
    "catalogue",
    "configuration",
    "contracts",
    "dashboard",
    "deliveries",
    "departments",
    "evaluations",
    "finance",
    "notifications",
    "reports",
    "requisitions",
    "stores",
    "suppliers",
    "users",
}


class AuditLogBase:
    """Shared read-only audit trail browsing and filtering."""

    permission_classes = [CanAccessProcurement]
    serializer_class = AuditLogSerializer
    queryset = AuditLog.objects.select_related("actor")
    module_scope = PROCUREMENT_MODULES

    def _is_admin(self, user):
        return is_admin(user)

    def get_queryset(self):
        return self.apply_filters(super().get_queryset(), include_role=True)

    def apply_filters(self, queryset, *, include_role):
        user = self.request.user

        if not self._is_admin(user):
            if is_auditor(user):
                queryset = queryset.filter(module__in=AUDITOR_MODULES)
            else:
                queryset = queryset.filter(module__in=self.module_scope)

        params = self.request.query_params

        module = params.get("module")
        if module:
            queryset = queryset.filter(module=module)

        action = params.get("action")
        if action:
            queryset = queryset.filter(action=action)

        object_type = params.get("object_type")
        if object_type:
            labels = [label.strip() for label in object_type.split(",") if label.strip()]
            queryset = queryset.filter(object_type__in=labels)

        object_id = params.get("object_id")
        if object_id:
            queryset = queryset.filter(object_id=object_id)

        actor = params.get("actor")
        if actor:
            queryset = queryset.filter(actor_id=actor)

        search = params.get("search")
        if search:
            queryset = queryset.filter(
                Q(object_repr__icontains=search)
                | Q(details__icontains=search)
            )

        date_from = params.get("date_from")
        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)

        date_to = params.get("date_to")
        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)

        if include_role:
            role = params.get("role")
            if role:
                keys = [key.strip() for key in role.split(",") if key.strip()]
                unknown = [key for key in keys if key not in ROLE_FILTER_KEYS]
                if unknown:
                    raise ValidationError({"role": f"Unknown role: {unknown[0]}."})
                values = ["" if key == "unknown" else key for key in keys]
                queryset = queryset.filter(actor_role__in=values)

        return queryset


class AuditLogListView(AuditLogBase, GenericAPIView):

    def get_permissions(self):
        if self.request.method in SAFE_METHODS and is_auditor(getattr(self.request, "user", None)):
            return [CanAccessAudit()]
        return super().get_permissions()

    @extend_schema(
        summary="List audit logs",
        parameters=[
            OpenApiParameter("module", str, description="Filter by module."),
            OpenApiParameter("action", str, description="Filter by action."),
            OpenApiParameter("object_type", str, description="Filter by object type."),
            OpenApiParameter("object_id", str, description="Filter by object ID."),
            OpenApiParameter(
                "actor", int, description="Filter by the ID of the user who acted."
            ),
            OpenApiParameter(
                "search", str,
                description="Search in object representation and details.",
            ),
            OpenApiParameter(
                "date_from", OpenApiTypes.DATE,
                description="Only entries on or after this date (YYYY-MM-DD).",
            ),
            OpenApiParameter(
                "date_to", OpenApiTypes.DATE,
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

    def get_permissions(self):
        if self.request.method in SAFE_METHODS and is_auditor(getattr(self.request, "user", None)):
            return [CanAccessAudit()]
        return super().get_permissions()

    @extend_schema(
        summary="Get an audit log entry",
        responses=AuditLogSerializer,
        tags=["AUDIT LOGS"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)


class AuditRoleCountsView(AuditLogBase, GenericAPIView):
    """Count the filtered events for every actor role."""

    permission_classes = [CanAccessAudit]

    @extend_schema(
        summary="Count audit events by actor role",
        parameters=[
            OpenApiParameter("module", str, description="Filter by module."),
            OpenApiParameter("action", str, description="Filter by action."),
            OpenApiParameter("object_type", str, description="Filter by object type (comma-separated)."),
            OpenApiParameter("object_id", str, description="Filter by object ID."),
            OpenApiParameter("actor", int, description="Filter by the ID of the user who acted."),
            OpenApiParameter("search", str, description="Search in object representation and details."),
            OpenApiParameter("date_from", OpenApiTypes.DATE, description="Only entries on or after this date."),
            OpenApiParameter("date_to", OpenApiTypes.DATE, description="Only entries on or before this date."),
        ],
        tags=["AUDIT LOGS"],
    )
    def get(self, request):
        queryset = self.apply_filters(super().get_queryset(), include_role=False)
        grouped = {
            (row["actor_role"] or "unknown"): row["count"]
            for row in queryset.values("actor_role").annotate(count=Count("id"))
        }
        counts = [
            {"role": key, "count": grouped.get(key, 0)}
            for key in (*ROLE_KEYS, "system", "unknown")
        ]
        return Response({"total": queryset.count(), "counts": counts})


class FinanceAuditLogListView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = AuditLogSerializer

    def get_permissions(self):
        if self.request.method in SAFE_METHODS and is_auditor(getattr(self.request, "user", None)):
            return [CanAccessAudit()]
        return super().get_permissions()

    @extend_schema(
        summary="List finance audit logs",
        description="Lists allowlisted financial events across the organisation, newest first. Date filters include whole Kampala business days.",
        parameters=[FinanceAuditFilterSerializer],
        responses=AuditLogSerializer(many=True),
        tags=["FINANCE"],
    )
    def get(self, request):
        query = FinanceAuditFilterSerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        filters = query.validated_data
        queryset = filter_organisation_dates(finance_audit_queryset(), "created_at", filters)
        for field in ("action", "module", "object_type", "object_id"):
            if field in filters:
                queryset = queryset.filter(**{field: filters[field]})
        if "actor" in filters:
            queryset = queryset.filter(actor_id=filters["actor"])
        if "search" in filters:
            text = filters["search"]
            queryset = queryset.filter(Q(object_repr__icontains=text) | Q(details__icontains=text))
        if "requisition_reference" in filters:
            queryset = filter_requisition_reference(queryset, filters["requisition_reference"])

        page = self.paginate_queryset(queryset)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)


class FinanceAuditLogDetailView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = FinanceAuditDetailSerializer

    def get_permissions(self):
        if self.request.method in SAFE_METHODS and is_auditor(getattr(self.request, "user", None)):
            return [CanAccessAudit()]
        return super().get_permissions()

    @extend_schema(
        summary="Get a finance audit entry",
        description="Returns an allowlisted event and its requisition summary when linked.",
        responses=FinanceAuditDetailSerializer,
        tags=["FINANCE"],
    )
    def get(self, request, pk):
        entry = get_object_or_404(finance_audit_queryset(), pk=pk)
        return Response(self.get_serializer(entry).data)
class AuditorOverviewView(APIView):
    """Read-only AU-001 overview for procurement, approvals, finance, exceptions, and audit."""

    permission_classes = [CanAccessAudit]

    @extend_schema(summary="Auditor dashboard overview", tags=["AUDIT LOGS"])
    def get(self, request):
        from approvals.models import ApprovalLevel, ApprovalRule, Delegation
        from contracts.models import Contract
        from deliveries.models import Delivery
        from requisitions.models import Requisition, RequisitionPayment, RequisitionReview, PurchaseOrder
        from configuration.models import BudgetAllocation
        from invoices.models import SupplierInvoice

        now = timezone.now()
        start_text, end_text = request.query_params.get("date_from"), request.query_params.get("date_to")
        start = parse_date(start_text) if start_text else None
        end = parse_date(end_text) if end_text else None
        if (start_text and start is None) or (end_text and end is None):
            return Response({"detail": "Use YYYY-MM-DD for date_from and date_to."}, status=400)
        if start and end and start > end:
            return Response({"date_to": "Use a date on or after date_from."}, status=400)

        def period(qs, field):
            if start:
                suffix = "__date__gte" if field.endswith("_at") else "__gte"
                qs = qs.filter(**{f"{field}{suffix}": start})
            if end:
                suffix = "__date__lte" if field.endswith("_at") else "__lte"
                qs = qs.filter(**{f"{field}{suffix}": end})
            return qs

        requisitions = period(Requisition.objects.all(), "created_at")
        recent_requisitions = requisitions.select_related("department", "requester").order_by("-created_at")[:10]
        recent_audit = period(AuditLog.objects.select_related("actor").filter(module__in=AUDITOR_MODULES), "created_at").order_by("-created_at")[:10]

        procurement_status = {row["status"]: row["count"] for row in requisitions.values("status").annotate(count=Count("id"))}
        approval_actions = period(AuditLog.objects.filter(module="approvals"), "created_at").values("action").annotate(count=Count("id"))
        approval_counts = {row["action"]: row["count"] for row in approval_actions}
        payment_status = {row["payment_status"]: row["count"] for row in requisitions.values("payment_status").annotate(count=Count("id"))}

        exceptions = requisitions.filter(
            Q(is_emergency=True)
            | Q(status__in=[Requisition.Status.RETURNED_FOR_REVISION, Requisition.Status.REJECTED, Requisition.Status.DISPUTED])
            | Q(budget_exception_requested_at__isnull=False)
            | Q(exception_authorized_at__isnull=False)
            | Q(is_legal_hold=True)
        ).select_related("department", "requester").order_by("-updated_at")[:10]

        audit_counts = {
            row["module"]: row["count"]
            for row in period(AuditLog.objects.filter(module__in=AUDITOR_MODULES), "created_at").values("module").annotate(count=Count("id"))
        }

        data = {
            "procurement_activity": {
                "counts": {
                    "total_requisitions": requisitions.count(),
                    "by_status": procurement_status,
                    "purchase_orders": PurchaseOrderCount(),
                    "deliveries": Delivery.objects.count(),
                    "contracts": Contract.objects.count(),
                },
                "recent": [
                    {
                        "id": item.pk,
                        "title": item.title,
                        "status": item.status,
                        "payment_status": item.payment_status,
                        "department": getattr(item.department, "name", None),
                        "requester": item.requester.get_username() if item.requester_id else None,
                        "created_at": item.created_at,
                        "submitted_at": item.submitted_at,
                    }
                    for item in recent_requisitions
                ],
            },
            "approvals": {
                "counts": {
                    "pending_requisitions": requisitions.filter(status=Requisition.Status.SUBMITTED).count(),
                    "approved_requisitions": requisitions.filter(status=Requisition.Status.APPROVED).count(),
                    "returned_requisitions": requisitions.filter(status=Requisition.Status.RETURNED_FOR_REVISION).count(),
                    "rejected_requisitions": requisitions.filter(status=Requisition.Status.REJECTED).count(),
                    "active_delegations": Delegation.objects.filter(is_active=True).count(),
                    "approval_levels": ApprovalLevel.objects.filter(is_active=True).count(),
                    "approval_rules": ApprovalRule.objects.filter(is_active=True).count(),
                    "approval_actions": approval_counts,
                },
                "recent": AuditLogSerializer(
                    period(AuditLog.objects.select_related("actor").filter(module__in=["approvals", "requisitions"], action__in=["approve", "reject", "return", "submit"]), "created_at").order_by("-created_at")[:10],
                    many=True,
                ).data,
            },
            "financial_records": {
                "counts": {
                    "by_payment_status": payment_status,
                    "payments_recorded": period(RequisitionPayment.objects.all(), "payment_date").count(),
                    "budget_exception_requested": requisitions.filter(budget_exception_requested_at__isnull=False).count(),
                    "budget_exception_authorized": requisitions.filter(exception_authorized_at__isnull=False).count(),
                },
                "recent_payments": list(
                    period(RequisitionPayment.objects.select_related("requisition"), "payment_date").order_by("-payment_date", "-id")[:10].values(
                        "id", "requisition_id", "amount", "currency", "transaction_reference", "payment_date", "status", "confirmed_at"
                    )
                ),
            },
            "exceptions": {
                "counts": {
                    "emergency": requisitions.filter(is_emergency=True).count(),
                    "returned": requisitions.filter(status=Requisition.Status.RETURNED_FOR_REVISION).count(),
                    "rejected": requisitions.filter(status=Requisition.Status.REJECTED).count(),
                    "disputed": requisitions.filter(status=Requisition.Status.DISPUTED).count(),
                    "budget_exception_requested": requisitions.filter(budget_exception_requested_at__isnull=False).count(),
                    "budget_exception_authorized": requisitions.filter(exception_authorized_at__isnull=False).count(),
                    "legal_hold": requisitions.filter(is_legal_hold=True).count(),
                },
                "items": [
                    {
                        "id": item.pk,
                        "title": item.title,
                        "status": item.status,
                        "department": getattr(item.department, "name", None),
                        "is_emergency": item.is_emergency,
                        "budget_exception_requested": item.budget_exception_requested_at is not None,
                        "budget_exception_authorized": item.exception_authorized_at is not None,
                        "is_legal_hold": item.is_legal_hold,
                        "updated_at": item.updated_at,
                    }
                    for item in exceptions
                ],
            },
            "audit_items": {
                "counts": {
                    "total": period(AuditLog.objects.filter(module__in=AUDITOR_MODULES), "created_at").count(),
                    "by_module": audit_counts,
                },
                "recent": AuditLogSerializer(recent_audit, many=True).data,
            },
            "generated_at": now,
        }
        from .models import AuditException
        activity = period(AuditLog.objects.filter(module__in=AUDITOR_MODULES), "created_at")
        grouped = activity.annotate(month=TruncMonth("created_at")).values("month").annotate(count=Count("id")).order_by("month")
        exceptions_qs = period(AuditException.objects.all(), "created_at")
        exception_counts = {row["exception_type"]: row["count"] for row in exceptions_qs.values("exception_type").annotate(count=Count("id"))}
        reviews = period(RequisitionReview.objects.filter(decision="approved").select_related("requisition", "level"), "created_at")
        on_time = total_eligible = 0
        from notifications.services import approval_deadline
        for review in reviews.iterator():
            due = approval_deadline(review.requisition, review.level) if review.level_id else None
            if due is not None:
                total_eligible += 1
                on_time += review.created_at <= due

        budget = period(BudgetAllocation.objects.all(), "created_at").aggregate(total=Sum("amount"))["total"] or 0
        committed = period(PurchaseOrder.objects.all(), "generated_at").aggregate(total=Sum("total"))["total"] or 0
        invoiced = period(SupplierInvoice.objects.exclude(status="REJECTED"), "invoice_date").aggregate(total=Sum("amount"))["total"] or 0
        paid = period(RequisitionPayment.objects.all(), "payment_date").aggregate(total=Sum("amount"))["total"] or 0
        data["period_metrics"] = {
            "date_from": start.isoformat() if start else None,
            "date_to": end.isoformat() if end else None,
            "money_totals": {"budget": budget, "committed": committed, "invoiced": invoiced, "paid": paid},
            "monthly_activity": [{"month": row["month"].date().isoformat(), "count": row["count"]} for row in grouped],
            "exception_counts_by_type": exception_counts,
            "approvals_on_time": {"eligible": total_eligible, "on_time": on_time,
                                  "share": round(on_time / total_eligible, 4) if total_eligible else None},
        }
        return Response(data)


def PurchaseOrderCount():
    from requisitions.models import PurchaseOrder

    return PurchaseOrder.objects.count()
