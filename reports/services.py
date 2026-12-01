"""Build bounded, JSON-safe snapshots from data already stored by the PMS."""

from datetime import timedelta
from decimal import Decimal, localcontext

from django.contrib.auth import get_user_model
from rest_framework.exceptions import ValidationError

from approvals.models import ApprovalLevel, ApprovalRule, Delegation
from audit.models import AuditLog, PROCUREMENT_MODULES
from configuration.models import (
    EscalationRule,
    FinancialYear,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
)
from configuration.services import filter_organisation_dates, organisation_today
from departments.models import Department
from requisitions.budget import default_financial_year, department_budget, holder_department_budget
from requisitions.budget_holder_scope import requests_in_holder_scope
from requisitions.models import (
    FinanceBudgetValidation,
    PurchaseOrder,
    Requisition,
    RequisitionAttachment,
    RequisitionItem,
    RequisitionPayment,
)
from requisitions.services import requisition_total
from django.db.models import Sum

from .models import AUDITOR_REPORT_TYPES, DEPARTMENT_REPORT_TYPES, ReportType
from evaluations.models import SupplierEvaluation

MAX_REPORT_ROWS = 10_000
REPORT_EXPORT_FORMATS = ("csv", "json")



REPORT_CATALOG = [
    {"report_type": ReportType.AUDITOR_SUMMARY, "name": "Audit summary", "description": "Period summary of procurement, finance, approvals, exceptions and audit activity.", "audience": "auditor", "filters": ["date_from", "date_to"]},
    {"report_type": ReportType.AUDITOR_EXCEPTIONS, "name": "Audit exceptions", "description": "Recorded exceptions and their status.", "audience": "auditor", "filters": ["date_from", "date_to", "exception_type"]},
    {"report_type": ReportType.AUDITOR_FINDINGS, "name": "Audit findings", "description": "Recorded findings, responsible managers and status.", "audience": "auditor", "filters": ["date_from", "date_to", "finding_area"]},
    {"report_type": ReportType.AUDITOR_APPROVALS, "name": "Audit approvals", "description": "Approval decisions recorded by the workflow.", "audience": "auditor", "filters": ["date_from", "date_to"]},
    {"report_type": ReportType.AUDITOR_TRAIL, "name": "Audit trail", "description": "Audit events recorded across all modules.", "audience": "auditor", "filters": ["date_from", "date_to", "module", "action"]},
    {
        "report_type": ReportType.CONSUMPTION,
        "name": "Stock consumption",
        "description": "Issued stock quantities and values by department and item.",
        "audience": "administrator",
        "filters": ["date_from", "date_to", "department", "stock_item", "catalogue_item"],
    },
    {
        "report_type": ReportType.SYSTEM_ACTIVITY,
        "name": "System activity",
        "description": "Audit trail activity recorded across the system.",
        "audience": "administrator",
        "filters": ["date_from", "date_to", "module", "action"],
    },
    {
        "report_type": ReportType.PROCUREMENT_ACTIVITY,
        "name": "Procurement activity",
        "description": (
            "Audit events for procurement work: requisitions, suppliers, "
            "deliveries, and report exports, filterable by module and action."
        ),
        "audience": "administrator",
        "filters": ["date_from", "date_to", "module", "action"],
    },
    {
        "report_type": ReportType.PROCUREMENT_RULES,
        "name": "Procurement rules",
        "description": "Procurement methods, value bands, currencies, and rule requirements.",
        "audience": "administrator",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.APPROVAL_WORKFLOWS,
        "name": "Approval workflows",
        "description": "Approval levels, approval rules, and delegated approval authority.",
        "audience": "administrator",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.DEPARTMENTS,
        "name": "Departments",
        "description": "Departments, their current heads, and active status.",
        "audience": "administrator",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.USER_ACCOUNTS,
        "name": "User accounts",
        "description": "User account names, role flags, active status, and login dates.",
        "audience": "administrator",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.SYSTEM_CONFIGURATION,
        "name": "System configuration",
        "description": "Non-secret settings, workflow routes, stages, and escalation rules.",
        "audience": "administrator",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.DEPARTMENT_REQUESTS,
        "name": "Department requests",
        "description": (
            "The department's purchase requests with their status, estimated "
            "total, current approval stage and any rejection or return reason."
        ),
        "audience": "department_head",
        "filters": ["department", "date_from", "date_to", "status"],
    },
    {
        "report_type": ReportType.DEPARTMENT_SPENDING,
        "name": "Department spending",
        "description": (
            "The department's budget for a financial year: allocated, "
            "pending, committed, spent and available, by cost centre and "
            "budget line."
        ),
        "audience": "department_head",
        "filters": ["department", "financial_year"],
    },
    {
        "report_type": ReportType.DEPARTMENT_PROCUREMENT,
        "name": "Department procurement activity",
        "description": (
            "The items the department has requested, line by line, with "
            "quantities, estimated costs and the status of each request."
        ),
        "audience": "department_head",
        "filters": ["department", "date_from", "date_to", "status"],
    },
    {
        "report_type": ReportType.EVALUATION_RECOMMENDATION,
        "name": "Evaluation recommendation",
        "description": "Supplier evaluation recommendations and weighted scores for procurement decisions.",
        "audience": "administrator",
        "filters": ["supplier", "committee_member", "date_from", "date_to"],
    },
    
    {
        "report_type": ReportType.FINANCE_BUDGET_VALIDATIONS,
        "name": "Finance budget validations",
        "description": "Budget validation decisions, requested amounts, available funds and Finance reviewers.",
        "audience": "finance",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.FINANCE_PAYMENTS,
        "name": "Finance payments",
        "description": "Confirmed payments, suppliers, transaction references and payment dates.",
        "audience": "finance",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.FINANCE_PURCHASE_ORDERS,
        "name": "Finance purchase orders",
        "description": "Purchase order values, suppliers and dispatch information.",
        "audience": "finance",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.FINANCE_DOCUMENT_VERIFICATIONS,
        "name": "Finance document verifications",
        "description": "Document verification decisions, reviewers and review timestamps.",
        "audience": "finance",
        "filters": ["date_from", "date_to"],
    },
]


def _date_filter(queryset, filters, field="created_at"):
    return filter_organisation_dates(queryset, field, filters)


def _plain(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _build_system_activity(filters):
    records = AuditLog.objects.select_related("actor").all()
    records = _date_filter(records, filters)
    if filters.get("module"):
        records = records.filter(module__iexact=filters["module"])
    if filters.get("action"):
        records = records.filter(action__iexact=filters["action"])
    columns = ["id", "created_at", "actor", "action", "module", "object_type", "object_id", "object_repr", "details", "status"]
    rows = [
        {
            "id": row.pk,
            "created_at": row.created_at.isoformat(),
            "actor": row.actor.get_username() if row.actor_id else None,
            "action": row.action,
            "module": row.module,
            "object_type": row.object_type,
            "object_id": row.object_id,
            "object_repr": row.object_repr,
            "details": row.details,
            "status": row.status,
        }
        for row in records.order_by("-created_at", "-id")[: MAX_REPORT_ROWS + 1]
    ]
    return columns, rows


def _build_procurement_activity(filters):
    """Audit events scoped to procurement modules."""
    records = AuditLog.objects.select_related("actor").filter(module__in=PROCUREMENT_MODULES)
    records = _date_filter(records, filters)
    if filters.get("module"):
        records = records.filter(module__iexact=filters["module"])
    if filters.get("action"):
        records = records.filter(action__iexact=filters["action"])
    columns = ["id", "created_at", "actor", "action", "module", "object_type", "object_id", "object_repr", "details", "status"]
    rows = [
        {
            "id": row.pk,
            "created_at": row.created_at.isoformat(),
            "actor": row.actor.get_username() if row.actor_id else None,
            "action": row.action,
            "module": row.module,
            "object_type": row.object_type,
            "object_id": row.object_id,
            "object_repr": row.object_repr,
            "details": row.details,
            "status": row.status,
        }
        for row in records.order_by("-created_at", "-id")[: MAX_REPORT_ROWS + 1]
    ]
    return columns, rows


def _build_procurement_rules(filters):
    records = _date_filter(ProcurementRule.objects.all(), filters)
    columns = ["id", "name", "code", "description", "procurement_method", "min_amount", "max_amount", "requires_rfq", "requires_board_approval", "currency", "is_active", "created_at"]
    rows = [
        {
            "id": row.pk,
            "name": row.name,
            "code": row.code,
            "description": row.description,
            "procurement_method": row.get_procurement_method_display(),
            "min_amount": str(row.min_amount),
            "max_amount": str(row.max_amount) if row.max_amount is not None else None,
            "requires_rfq": row.requires_rfq,
            "requires_board_approval": row.requires_board_approval,
            "currency": row.currency,
            "is_active": row.is_active,
            "created_at": row.created_at.isoformat(),
        }
        for row in records.order_by("min_amount", "id")[: MAX_REPORT_ROWS + 1]
    ]
    return columns, rows


def _build_approval_workflows(filters):
    rows = []
    for row in _date_filter(ApprovalLevel.objects.all(), filters).order_by("order", "id")[: MAX_REPORT_ROWS + 1]:
        rows.append({"record_type": "approval_level", "id": row.pk, "name": row.name, "order": row.order, "role": row.role, "description": row.description, "is_active": row.is_active, "start_date": None, "end_date": None, "created_at": row.created_at.isoformat()})
    for row in _date_filter(ApprovalRule.objects.select_related("level"), filters).order_by("min_amount", "id")[: MAX_REPORT_ROWS + 1]:
        rows.append({"record_type": "approval_rule", "id": row.pk, "name": row.name, "order": row.level.order if row.level_id else None, "role": row.level.role if row.level_id else None, "description": row.description, "is_active": row.is_active, "procurement_method": row.get_procurement_method_display(), "min_amount": str(row.min_amount), "max_amount": str(row.max_amount) if row.max_amount is not None else None, "required_approvals": row.required_approvals, "start_date": None, "end_date": None, "created_at": row.created_at.isoformat()})
    for row in _date_filter(Delegation.objects.select_related("delegator", "delegate"), filters).order_by("-start_date", "id")[: MAX_REPORT_ROWS + 1]:
        rows.append({"record_type": "delegation", "id": row.pk, "name": f"{row.delegator.get_username()} → {row.delegate.get_username()}", "order": None, "role": row.scope, "description": row.reason, "is_active": row.is_active, "start_date": row.start_date.isoformat(), "end_date": row.end_date.isoformat(), "created_at": row.created_at.isoformat()})
    columns = ["record_type", "id", "name", "order", "role", "description", "is_active", "procurement_method", "min_amount", "max_amount", "required_approvals", "start_date", "end_date", "created_at"]
    return columns, rows[: MAX_REPORT_ROWS + 1]


def _build_departments(filters):
    records = _date_filter(Department.objects.select_related("head"), filters)
    columns = ["id", "name", "code", "description", "head", "is_active", "created_at", "updated_at"]
    rows = [
        {"id": row.pk, "name": row.name, "code": row.code, "description": row.description, "head": row.head.get_username() if row.head_id else None, "is_active": row.is_active, "created_at": row.created_at.isoformat(), "updated_at": row.updated_at.isoformat()}
        for row in records.order_by("name", "id")[: MAX_REPORT_ROWS + 1]
    ]
    return columns, rows


def _build_user_accounts(filters):
    User = get_user_model()
    date_field = "date_joined"
    records = _date_filter(User.objects.all(), filters, field=date_field)
    columns = ["id", "username", "first_name", "last_name", "email", "is_active", "is_staff", "is_superuser", "date_joined", "last_login"]
    rows = [
        {"id": row.pk, "username": row.get_username(), "first_name": row.first_name, "last_name": row.last_name, "email": row.email, "is_active": row.is_active, "is_staff": row.is_staff, "is_superuser": row.is_superuser, "date_joined": _plain(row.date_joined), "last_login": _plain(row.last_login)}
        for row in records.order_by("date_joined", "id")[: MAX_REPORT_ROWS + 1]
    ]
    return columns, rows


def _build_system_configuration(filters):
    rows = []
    for row in _date_filter(SystemSetting.objects.filter(is_secret=False), filters).order_by("group", "key")[: MAX_REPORT_ROWS + 1]:
        rows.append({"record_type": "setting", "id": row.pk, "name": row.label, "key": row.key, "group": row.group, "value": row.value, "description": row.description, "is_active": row.is_editable, "created_at": row.created_at.isoformat()})
    for row in _date_filter(WorkflowRoute.objects.all(), filters).order_by("name", "id")[: MAX_REPORT_ROWS + 1]:
        rows.append({"record_type": "workflow_route", "id": row.pk, "name": row.name, "key": row.code, "group": row.requisition_type, "value": row.get_requisition_type_display(), "description": row.description, "is_active": row.is_active, "created_at": row.created_at.isoformat()})
    for row in _date_filter(WorkflowRouteStage.objects.select_related("route", "approval_level"), filters).order_by("route__name", "order", "id")[: MAX_REPORT_ROWS + 1]:
        rows.append({"record_type": "workflow_stage", "id": row.pk, "name": row.name, "key": row.route.code, "group": row.route.name, "value": row.approval_level.name if row.approval_level_id else None, "description": "Required" if row.is_required else "Optional", "is_active": True, "created_at": row.created_at.isoformat()})
    for row in _date_filter(EscalationRule.objects.select_related("route", "approval_level"), filters).order_by("escalate_after_hours", "id")[: MAX_REPORT_ROWS + 1]:
        rows.append({"record_type": "escalation_rule", "id": row.pk, "name": row.name, "key": row.escalate_to_role, "group": row.route.name if row.route_id else None, "value": row.escalate_after_hours, "description": row.description, "is_active": row.is_active, "created_at": row.created_at.isoformat()})
    columns = ["record_type", "id", "name", "key", "group", "value", "description", "is_active", "created_at"]
    return columns, rows[: MAX_REPORT_ROWS + 1]


# --------------------------------------------------------------------------
# Department reports (DH-010)
# --------------------------------------------------------------------------
def _build_department_requests(filters, department, *, holder=None):
    """The department's purchase requests, one row each."""
    records = (
        Requisition.objects.filter(department=department)
        .select_related("requester", "current_level")
        .prefetch_related("items")
    )
    records = _date_filter(records, filters)
    if filters.get("status"):
        records = records.filter(status=filters["status"])
    if holder is not None:
        records = requests_in_holder_scope(records.filter(submitted_at__isnull=False), holder)

    columns = ["id", "title", "requester", "request_type", "status", "is_emergency", "estimated_total", "item_count", "current_stage", "created_at", "submitted_at", "reason"]
    rows = [
        {
            "id": row.pk,
            "title": row.title,
            "requester": row.requester.get_username(),
            "request_type": row.get_request_type_display() if row.request_type else None,
            "status": row.get_status_display(),
            "is_emergency": row.is_emergency,
            "estimated_total": str(requisition_total(row)),
            "item_count": len(row.items.all()),
            "current_stage": (
                row.current_level.name
                if row.status == Requisition.Status.SUBMITTED and row.current_level_id
                else None
            ),
            "created_at": row.created_at.isoformat(),
            "submitted_at": _plain(row.submitted_at),
            "reason": row.rejection_reason or row.return_reason,
        }
        for row in records.order_by("-created_at", "-id")[: MAX_REPORT_ROWS + 1]
    ]
    return columns, rows


def _build_department_spending(filters, department, *, holder=None):
    """The department's budget for a financial year, with what has been used."""
    if filters.get("financial_year"):
        year = FinancialYear.objects.filter(pk=filters["financial_year"]).first()
        if year is None:
            raise ValidationError({"financial_year": "Financial year not found."})
    else:
        year = default_financial_year()

    budget = holder_department_budget(department, year, holder) if holder is not None else department_budget(department, year)
    year_name = year.name if year else None
    rows = []

    def add(record_type, name, amount, code="", gl_code=""):
        rows.append(
            {
                "financial_year": year_name,
                "record_type": record_type,
                "name": name,
                "code": code,
                "gl_code": gl_code,
                "amount": str(amount) if amount is not None else None,
            }
        )

    add("summary", "Allocated", budget["allocated"])
    add("summary", "Pending", budget["pending"])
    add("summary", "Committed", budget["committed"])
    add("summary", "Spent", budget["spent"])
    add("summary", "Available", budget["available"])
    add("summary", "Utilization (%)", budget["utilization_percent"])
    for center in budget["cost_centers"]:
        add("cost_center", center["name"], center["allocated"], code=center["code"])
        for line in center["lines"]:
            add("budget_line", line["name"], line["amount"], code=line["code"], gl_code=line["gl_code"])

    columns = ["financial_year", "record_type", "name", "code", "gl_code", "amount"]
    return columns, rows


def _build_department_procurement(filters, department, *, holder=None):
    """The items the department has requested, one row per item."""
    items = (
        RequisitionItem.objects.filter(requisition__department=department)
        .exclude(requisition__status=Requisition.Status.DRAFT)
        .select_related("requisition", "requisition__requester", "catalogue_item")
    )
    items = filter_organisation_dates(items, "requisition__submitted_at", filters)
    if filters.get("status"):
        items = items.filter(requisition__status=filters["status"])
    if holder is not None:
        scoped = requests_in_holder_scope(
            Requisition.objects.filter(department=department, submitted_at__isnull=False), holder,
        )
        items = items.filter(requisition_id__in=scoped.values("pk"))

    columns = ["request_id", "title", "requester", "status", "is_emergency", "item", "item_type", "quantity", "estimated_unit_cost", "line_total", "submitted_at"]
    rows = []
    for row in items.order_by("-requisition__submitted_at", "requisition_id", "id")[: MAX_REPORT_ROWS + 1]:
        cost = row.estimated_unit_cost
        rows.append(
            {
                "request_id": row.requisition_id,
                "title": row.requisition.title,
                "requester": row.requisition.requester.get_username(),
                "status": row.requisition.get_status_display(),
                "is_emergency": row.requisition.is_emergency,
                "item": row.display_name,
                "item_type": (
                    row.catalogue_item.get_type_display()
                    if row.catalogue_item_id
                    else row.requisition.get_request_type_display()
                ),
                "quantity": row.quantity,
                "estimated_unit_cost": str(cost) if cost is not None else None,
                "line_total": str(cost * row.quantity) if cost is not None else None,
                "submitted_at": _plain(row.requisition.submitted_at),
            }
        )
    return columns, rows


def _build_finance_budget_validations(filters):
    records = FinanceBudgetValidation.objects.select_related(
        "requisition", "financial_year", "validated_by"
    )
    records = _date_filter(records, filters, "validated_at")

    columns = [
        "requisition_id",
        "requisition_title",
        "financial_year",
        "requested_amount",
        "available_amount",
        "is_sufficient",
        "message",
        "validated_by",
        "validated_at",
    ]

    rows = [
        {
            "requisition_id": row.requisition_id,
            "requisition_title": row.requisition.title,
            "financial_year": str(row.financial_year) if row.financial_year_id else None,
            "requested_amount": _plain(row.requested_amount),
            "available_amount": _plain(row.available_amount),
            "is_sufficient": row.is_sufficient,
            "message": row.message,
            "validated_by": row.validated_by.get_username() if row.validated_by_id else None,
            "validated_at": _plain(row.validated_at),
        }
        for row in records.order_by("-validated_at", "-pk")[:MAX_REPORT_ROWS + 1]
    ]

    return columns, rows


def _build_finance_payments(filters):
    records = RequisitionPayment.objects.select_related(
        "requisition", "confirmed_by"
    )

    if filters.get("date_from"):
        records = records.filter(payment_date__gte=filters["date_from"])
    if filters.get("date_to"):
        records = records.filter(payment_date__lte=filters["date_to"])

    columns = [
        "requisition_id",
        "requisition_title",
        "supplier_name",
        "amount",
        "currency",
        "payment_date",
        "payment_method",
        "transaction_reference",
        "status",
        "confirmed_by",
        "confirmed_at",
    ]

    rows = [
        {
            "requisition_id": row.requisition_id,
            "requisition_title": row.requisition.title,
            "supplier_name": row.supplier_name,
            "amount": _plain(row.amount),
            "currency": row.currency,
            "payment_date": _plain(row.payment_date),
            "payment_method": row.payment_method,
            "transaction_reference": row.transaction_reference,
            "status": row.get_status_display(),
            "confirmed_by": row.confirmed_by.get_username() if row.confirmed_by_id else None,
            "confirmed_at": _plain(row.confirmed_at),
        }
        for row in records.order_by("-payment_date", "-pk")[:MAX_REPORT_ROWS + 1]
    ]

    return columns, rows


def _build_finance_purchase_orders(filters):
    records = PurchaseOrder.objects.select_related(
        "requisition", "generated_by", "dispatched_by"
    )
    records = _date_filter(records, filters, "generated_at")

    columns = [
        "requisition_id",
        "requisition_title",
        "supplier_name",
        "total",
        "currency",
        "delivery_status",
        "generated_by",
        "generated_at",
        "dispatched_by",
        "dispatched_at",
        "expected_delivery_date",
    ]

    rows = [
        {
            "requisition_id": row.requisition_id,
            "requisition_title": row.requisition_title,
            "supplier_name": row.supplier_name,
            "total": _plain(row.total),
            "currency": row.currency,
            "delivery_status": row.get_delivery_status_display(),
            "generated_by": row.generated_by.get_username() if row.generated_by_id else None,
            "generated_at": _plain(row.generated_at),
            "dispatched_by": row.dispatched_by.get_username() if row.dispatched_by_id else None,
            "dispatched_at": _plain(row.dispatched_at),
            "expected_delivery_date": _plain(row.expected_delivery_date),
        }
        for row in records.order_by("-generated_at", "-pk")[:MAX_REPORT_ROWS + 1]
    ]

    return columns, rows


def _build_finance_document_verifications(filters):
    records = RequisitionAttachment.objects.select_related(
        "requisition", "uploaded_by", "reviewed_by"
    )
    records = _date_filter(records, filters, "uploaded_at")

    columns = [
        "requisition_id",
        "requisition_title",
        "document_name",
        "verification_status",
        "uploaded_by",
        "uploaded_at",
        "reviewed_by",
        "reviewed_at",
        "verification_comment",
    ]

    rows = [
        {
            "requisition_id": row.requisition_id,
            "requisition_title": row.requisition.title,
            "document_name": row.original_name,
            "verification_status": row.get_verification_status_display(),
            "uploaded_by": row.uploaded_by.get_username() if row.uploaded_by_id else None,
            "uploaded_at": _plain(row.uploaded_at),
            "reviewed_by": row.reviewed_by.get_username() if row.reviewed_by_id else None,
            "reviewed_at": _plain(row.reviewed_at),
            "verification_comment": row.verification_comment,
        }
        for row in records.order_by("-uploaded_at", "-pk")[:MAX_REPORT_ROWS + 1]
    ]

    return columns, rows


def consumption_filters(filters):
    end = filters.get("date_to") or organisation_today()
    start = filters.get("date_from") or (
        end - timedelta(days=min(29, end.toordinal() - 1))
    )
    if start > end:
        raise ValidationError({"date_to": "The end date must be on or after the start date."})
    return {**filters, "date_from": start, "date_to": end}


def consumption_snapshot(filters):
    from stores.models import StockIssueLine

    filters = consumption_filters(filters)
    issue_lines = filter_organisation_dates(StockIssueLine.objects.all(), "issue__issued_at", filters)
    for parameter, field in (
        ("department", "issue__department_id"),
        ("stock_item", "stock_item_id"),
        ("catalogue_item", "stock_item__catalogue_item_id"),
    ):
        if parameter in filters:
            issue_lines = issue_lines.filter(**{field: filters[parameter]})

    grouped = issue_lines.order_by().values_list(
        "issue__department_id", "issue__department__name", "stock_item_id",
        "stock_item__item_name", "stock_item__unit",
    ).annotate(quantity=Sum("quantity"), value=Sum("line_value"))
    departments, items = {}, {}
    with localcontext() as context:
        context.prec = 60
        total_quantity, total_value = 0, Decimal(0)
        for department_id, department, item_id, item_name, unit, quantity, value in grouped:
            quantity = int(quantity)
            total_quantity += quantity
            total_value += value
            department_row = departments.setdefault(
                department_id, {"department": department, "department_id": department_id, "quantity": 0, "value": Decimal(0)},
            )
            item_row = items.setdefault(
                item_id, {"stock_item": item_id, "item_name": item_name, "unit": unit, "quantity": 0, "value": Decimal(0)},
            )
            for row in (department_row, item_row):
                row["quantity"] += quantity
                row["value"] += value

    def ordered_rows(rows, key):
        return [
            {**row, "value": format(row["value"], ".2f")}
            for row in sorted(rows, key=lambda row: (row["value"], -row[key]), reverse=True)
        ]

    period = {key: filters[key].isoformat() for key in ("date_from", "date_to")}
    total = {"quantity": total_quantity, "value": format(total_value, ".2f")}
    by_department = ordered_rows(departments.values(), "department_id")
    by_item = ordered_rows(items.values(), "stock_item")
    summary = {"period": period, "total": total, "by_department": by_department, "by_item": by_item}
    columns = ["group", "date_from", "date_to", "department_id", "department", "stock_item",
               "item_name", "unit", "quantity", "value"]
    rows = [{"group": "total", **period, **total}]
    rows.extend({"group": "department", **period, **row} for row in by_department)
    rows.extend({"group": "item", **period, **row} for row in by_item)
    return columns, rows, summary


def _build_consumption(filters):
    columns, rows, _ = consumption_snapshot(filters)
    return columns, rows


def _build_evaluation_recommendation(filters):
    """Build evaluation recommendation report with weighted scores."""
    supplier_id = filters.get("supplier")
    committee_member_id = filters.get("committee_member")
    queryset = filter_organisation_dates(
        SupplierEvaluation.objects.select_related("committee_member", "supplier"),
        "evaluation_date", filters,
    )
    if supplier_id:
        queryset = queryset.filter(supplier_id=supplier_id)
    if committee_member_id:
        queryset = queryset.filter(committee_member_id=committee_member_id)

    columns = [
        "id",
        "supplier_name",
        "committee_member_email",
        "score",
        "recommendation",
        "evaluation_date",
    ]

    rows = [
        {
            "id": row.pk,
            "supplier_name": row.supplier.name,
            "committee_member_email": row.committee_member.email,
            "score": str(row.score) if row.score is not None else None,
            "recommendation": row.get_recommendation_display() if row.recommendation else None,
            "evaluation_date": row.evaluation_date.isoformat() if row.evaluation_date else None,
        }
        for row in queryset.order_by("-evaluation_date", "-pk")[: MAX_REPORT_ROWS + 1]
    ]
    return columns, rows


def _build_auditor_report(report_type, filters):
    from audit.models import AuditException, AuditFinding
    if report_type == ReportType.AUDITOR_SUMMARY:
        from audit.models import AuditLog
        from invoices.models import SupplierInvoice
        from requisitions.models import PurchaseOrder, Requisition, RequisitionPayment
        logs = _date_filter(AuditLog.objects.all(), filters)
        requisitions = _date_filter(Requisition.objects.all(), filters)
        orders = _date_filter(PurchaseOrder.objects.all(), filters, "generated_at")
        invoices = _date_filter(SupplierInvoice.objects.all(), filters, "invoice_date")
        payments = _date_filter(RequisitionPayment.objects.all(), filters, "payment_date")
        exceptions = _date_filter(AuditException.objects.all(), filters)
        findings = _date_filter(AuditFinding.objects.all(), filters)
        return ["measure", "count"], [
            {"measure": "requisitions", "count": requisitions.count()},
            {"measure": "purchase_orders", "count": orders.count()},
            {"measure": "invoices", "count": invoices.count()},
            {"measure": "payments", "count": payments.count()},
            {"measure": "audit_events", "count": logs.count()},
            {"measure": "exceptions", "count": exceptions.count()},
            {"measure": "findings", "count": findings.count()},
        ]
    if report_type == ReportType.AUDITOR_EXCEPTIONS:
        qs = _date_filter(AuditException.objects.all(), filters)
        if filters.get("exception_type"):
            qs = qs.filter(exception_type=filters["exception_type"])
        cols = ["id", "record_type", "record_id", "exception_type", "severity", "description", "status", "finding_id", "created_at"]
        rows = [{"id": o.pk, "record_type": o.record_type, "record_id": o.record_id,
                 "exception_type": o.exception_type, "severity": o.severity,
                 "description": o.description, "status": o.status, "finding_id": o.finding_id,
                 "created_at": o.created_at.isoformat()}
                for o in qs.order_by("-created_at", "-pk")[:MAX_REPORT_ROWS + 1]]
        return cols, rows
    if report_type == ReportType.AUDITOR_FINDINGS:
        qs = _date_filter(AuditFinding.objects.all(), filters)
        if filters.get("finding_area"):
            qs = qs.filter(area=filters["finding_area"])
        cols = ["id", "title", "area", "severity", "status", "responsible_id", "description", "created_at"]
        rows = [{"id": o.pk, "title": o.title, "area": o.area, "severity": o.severity,
                 "status": o.status, "responsible_id": o.responsible_id,
                 "description": o.description, "created_at": o.created_at.isoformat()}
                for o in qs.order_by("-created_at", "-pk")[:MAX_REPORT_ROWS + 1]]
        return cols, rows
    from audit.models import AuditLog
    qs = _date_filter(AuditLog.objects.select_related("actor").all(), filters)
    if report_type == ReportType.AUDITOR_APPROVALS:
        qs = qs.filter(action__in=["approve", "reject", "return"], module__in=["approvals", "requisitions"])
    else:
        if filters.get("module"):
            qs = qs.filter(module__iexact=filters["module"])
        if filters.get("action"):
            qs = qs.filter(action__iexact=filters["action"])
    cols = ["id", "created_at", "actor", "action", "module", "object_type", "object_id", "object_repr", "details", "status"]
    rows = [{"id": o.pk, "created_at": o.created_at.isoformat(),
             "actor": o.actor.get_username() if o.actor_id else o.actor_name_snapshot,
             "action": o.action, "module": o.module, "object_type": o.object_type,
             "object_id": o.object_id, "object_repr": o.object_repr,
             "details": o.details, "status": o.status}
            for o in qs.order_by("-created_at", "-pk")[:MAX_REPORT_ROWS + 1]]
    return cols, rows


BUILDERS = {
    ReportType.AUDITOR_SUMMARY: lambda filters: _build_auditor_report(ReportType.AUDITOR_SUMMARY, filters),
    ReportType.AUDITOR_EXCEPTIONS: lambda filters: _build_auditor_report(ReportType.AUDITOR_EXCEPTIONS, filters),
    ReportType.AUDITOR_FINDINGS: lambda filters: _build_auditor_report(ReportType.AUDITOR_FINDINGS, filters),
    ReportType.AUDITOR_APPROVALS: lambda filters: _build_auditor_report(ReportType.AUDITOR_APPROVALS, filters),
    ReportType.AUDITOR_TRAIL: lambda filters: _build_auditor_report(ReportType.AUDITOR_TRAIL, filters),
    ReportType.CONSUMPTION: _build_consumption,
    ReportType.SYSTEM_ACTIVITY: _build_system_activity,
    ReportType.PROCUREMENT_ACTIVITY: _build_procurement_activity,
    ReportType.PROCUREMENT_RULES: _build_procurement_rules,
    ReportType.APPROVAL_WORKFLOWS: _build_approval_workflows,
    ReportType.DEPARTMENTS: _build_departments,
    ReportType.USER_ACCOUNTS: _build_user_accounts,
    ReportType.SYSTEM_CONFIGURATION: _build_system_configuration,
    ReportType.DEPARTMENT_REQUESTS: _build_department_requests,
    ReportType.DEPARTMENT_SPENDING: _build_department_spending,
    ReportType.DEPARTMENT_PROCUREMENT: _build_department_procurement,
    ReportType.EVALUATION_RECOMMENDATION: _build_evaluation_recommendation,
    
    ReportType.FINANCE_BUDGET_VALIDATIONS: _build_finance_budget_validations,
    ReportType.FINANCE_PAYMENTS: _build_finance_payments,
    ReportType.FINANCE_PURCHASE_ORDERS: _build_finance_purchase_orders,
    ReportType.FINANCE_DOCUMENT_VERIFICATIONS: _build_finance_document_verifications,
}


def build_report(report_type, filters, department=None, *, holder=None):
    """Return columns, bounded rows, and a truncation flag for one report.

    Department reports (DH-010) are built for the ``department`` given.
    """

    if report_type in DEPARTMENT_REPORT_TYPES:
        columns, rows = BUILDERS[report_type](filters, department, holder=holder)
    else:
        columns, rows = BUILDERS[report_type](filters)
    is_truncated = len(rows) > MAX_REPORT_ROWS
    return columns, rows[:MAX_REPORT_ROWS], is_truncated

def build_report_summary(report_type, filters):
    """Calculate financial report aggregates from the complete filtered dataset."""

    if report_type == ReportType.CONSUMPTION:
        return consumption_snapshot(filters)[2]

    if report_type == ReportType.FINANCE_BUDGET_VALIDATIONS:
        records = FinanceBudgetValidation.objects.all()
        records = _date_filter(records, filters, "validated_at")
        totals = records.aggregate(
            requested_amount=Sum("requested_amount"),
            available_amount=Sum("available_amount"),
        )
        return {
            "total_validations": records.count(),
            "sufficient": records.filter(is_sufficient=True).count(),
            "insufficient": records.filter(is_sufficient=False).count(),
            "requested_amount": _plain(totals["requested_amount"]),
            "available_amount": _plain(totals["available_amount"]),
        }

    if report_type == ReportType.FINANCE_PAYMENTS:
        records = RequisitionPayment.objects.all()
        if filters.get("date_from"):
            records = records.filter(payment_date__gte=filters["date_from"])
        if filters.get("date_to"):
            records = records.filter(payment_date__lte=filters["date_to"])

        totals = records.aggregate(total_amount=Sum("amount"))
        return {
            "total_payments": records.count(),
            "total_amount": _plain(totals["total_amount"]),
        }

    if report_type == ReportType.FINANCE_PURCHASE_ORDERS:
        records = PurchaseOrder.objects.all()
        records = _date_filter(records, filters, "generated_at")
        totals = records.aggregate(total_value=Sum("total"))
        return {
            "total_purchase_orders": records.count(),
            "total_value": _plain(totals["total_value"]),
        }

    if report_type == ReportType.FINANCE_DOCUMENT_VERIFICATIONS:
        records = RequisitionAttachment.objects.all()
        records = _date_filter(records, filters, "uploaded_at")
        return {
            "total_documents": records.count(),
            "pending": records.filter(verification_status="pending").count(),
            "verified": records.filter(verification_status="verified").count(),
            "rejected": records.filter(verification_status="rejected").count(),
        }

    return {}
