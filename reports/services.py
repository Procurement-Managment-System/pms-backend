"""Build bounded, JSON-safe snapshots from data already stored by the PMS."""

from django.contrib.auth import get_user_model
from approvals.models import ApprovalLevel, ApprovalRule, Delegation
from audit.models import AuditLog
from configuration.models import (
    EscalationRule,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
)
from departments.models import Department

from .models import ReportType

MAX_REPORT_ROWS = 10_000

REPORT_CATALOG = [
    {
        "report_type": ReportType.SYSTEM_ACTIVITY,
        "name": "System activity",
        "description": "Audit trail activity recorded across the system.",
        "filters": ["date_from", "date_to", "module", "action"],
    },
    {
        "report_type": ReportType.PROCUREMENT_RULES,
        "name": "Procurement rules",
        "description": "Procurement methods, value bands, currencies, and rule requirements.",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.APPROVAL_WORKFLOWS,
        "name": "Approval workflows",
        "description": "Approval levels, approval rules, and delegated approval authority.",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.DEPARTMENTS,
        "name": "Departments",
        "description": "Departments, their current heads, and active status.",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.USER_ACCOUNTS,
        "name": "User accounts",
        "description": "User account names, role flags, active status, and login dates.",
        "filters": ["date_from", "date_to"],
    },
    {
        "report_type": ReportType.SYSTEM_CONFIGURATION,
        "name": "System configuration",
        "description": "Non-secret settings, workflow routes, stages, and escalation rules.",
        "filters": ["date_from", "date_to"],
    },
]


def _date_filter(queryset, filters, field="created_at"):
    if filters.get("date_from"):
        queryset = queryset.filter(**{f"{field}__date__gte": filters["date_from"]})
    if filters.get("date_to"):
        queryset = queryset.filter(**{f"{field}__date__lte": filters["date_to"]})
    return queryset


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


BUILDERS = {
    ReportType.SYSTEM_ACTIVITY: _build_system_activity,
    ReportType.PROCUREMENT_RULES: _build_procurement_rules,
    ReportType.APPROVAL_WORKFLOWS: _build_approval_workflows,
    ReportType.DEPARTMENTS: _build_departments,
    ReportType.USER_ACCOUNTS: _build_user_accounts,
    ReportType.SYSTEM_CONFIGURATION: _build_system_configuration,
}


def build_report(report_type, filters):
    """Return columns, bounded rows, and a truncation flag for one report."""

    columns, rows = BUILDERS[report_type](filters)
    is_truncated = len(rows) > MAX_REPORT_ROWS
    return columns, rows[:MAX_REPORT_ROWS], is_truncated
