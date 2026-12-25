import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from django.conf import settings

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.text import slugify
from zoneinfo import ZoneInfo
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework import serializers

from approvals.models import ApprovalLevel, ApprovalRule, Delegation
from core.permissions import acts_as_admin

from .models import (
    EscalationRule,
    ProcurementRule,
    RetentionPolicy,
    SystemSetting,
    WorkflowRoute,
    FinancialYear,
    BudgetAllocation,
    BudgetLine,
    ConfigurationChange,
)

# AD-010: only records that are closed and fully paid may leave the active
# workspace. Drafts, in-flight requests, disputes and approved-but-undelivered
# records are still required by the procurement workflow.
ARCHIVABLE_STATUSES = {
    "REJECTED",
    "RECEIVED",
    "DELIVERED",
    "VERIFIED",
}
CLOSED_WITHOUT_PAYMENT_STATUSES = {"REJECTED"}
_POLICY_UNSET = object()


def active_retention_policy(record_type=RetentionPolicy.RecordType.REQUISITION):
    return RetentionPolicy.objects.filter(
        record_type=record_type, is_active=True
    ).first()


def add_retention_years(value, years):
    """Add a decimal year period using calendar years and a 365-day fraction."""
    years = Decimal(str(years))
    whole_years = int(years)
    fraction_days = int(((years - whole_years) * Decimal("365")).quantize(Decimal("1")))
    target_year = value.year + whole_years
    try:
        anniversary = value.replace(year=target_year)
    except ValueError:
        anniversary = value.replace(year=target_year, day=28)
    return anniversary + timedelta(days=fraction_days)


def evaluate_requisition_archive(requisition, policy=_POLICY_UNSET, today=None):
    """Return the AD-010 eligibility decision for one requisition."""

    today = today or organisation_today()
    if policy is _POLICY_UNSET:
        policy = active_retention_policy()
    reasons = []

    if requisition.archived_at is not None:
        reasons.append("already archived")
    if requisition.is_legal_hold:
        reasons.append("legal hold")
    if requisition.status not in ARCHIVABLE_STATUSES:
        reasons.append("still required by workflow")
    if (
        requisition.status not in CLOSED_WITHOUT_PAYMENT_STATUSES
        and requisition.payment_status != "PAID"
    ):
        reasons.append("outstanding payment")
    if requisition.specification_delegations.filter(status="PENDING").exists():
        reasons.append("specification delegation pending")

    retention_years = policy.retention_years if policy else None
    last_activity_at = requisition.updated_at
    age_days = None
    eligible_on = None
    if last_activity_at is not None:
        last_activity_date = organisation_date(last_activity_at)
        age_days = max((today - last_activity_date).days, 0)
        if retention_years is not None:
            eligible_on = add_retention_years(last_activity_date, retention_years)
            if eligible_on > today:
                reasons.append("retention period not reached")

    if policy is None:
        reasons.append("no active retention policy")
    elif not policy.is_active:
        reasons.append("retention policy is inactive")

    return {
        "eligible": not reasons,
        "reasons": reasons,
        "retention_years": retention_years,
        "age_days": age_days,
        "last_activity_at": last_activity_at,
        "eligible_on": eligible_on,
    }


def evaluate_record_retention(record_type, last_activity_at, policy=_POLICY_UNSET, today=None):
    today = today or organisation_today()
    if policy is _POLICY_UNSET:
        policy = active_retention_policy(record_type)
    reasons = []
    age_days = None
    eligible_on = None
    if last_activity_at:
        activity_date = organisation_date(last_activity_at) if isinstance(last_activity_at, datetime) else last_activity_at
        age_days = max((today - activity_date).days, 0)
        if policy:
            eligible_on = add_retention_years(activity_date, policy.retention_years)
            if eligible_on > today:
                reasons.append("retention period not reached")
    if policy is None:
        reasons.append("no active retention policy")
    elif not policy.is_active:
        reasons.append("retention policy is inactive")
    return {"retention_years": policy.retention_years if policy else None,
            "age_days": age_days, "eligible_on": eligible_on, "reasons": reasons}


def attach_archive_evaluation(requisition, evaluation):
    for key, value in evaluation.items():
        setattr(requisition, key, value)
    return requisition


@transaction.atomic
def archive_requisition(requisition_id, request, reason=""):
    """Soft-archive one eligible requisition without deleting its history."""

    from audit.models import AuditLog
    from audit.services import diff, record_audit, snapshot

    policy = active_retention_policy()
    if policy is None:
        raise ValidationError(
            {"detail": "No active requisition retention policy is configured."}
        )

    from requisitions.models import Requisition

    requisition = (
        Requisition.objects.select_for_update().filter(pk=requisition_id).first()
    )
    if requisition is None:
        from rest_framework.exceptions import NotFound

        raise NotFound("Requisition not found.")
    evaluation = evaluate_requisition_archive(requisition, policy=policy)
    if not evaluation["eligible"]:
        raise ValidationError(
            {
                "detail": "This requisition cannot be archived: "
                + "; ".join(evaluation["reasons"])
                + "."
            }
        )

    from .archive_documents import move_request_documents

    move_request_documents(requisition)
    before = snapshot(requisition)
    requisition.archived_at = timezone.now()
    requisition.archived_by = request.user
    requisition.archive_reason = reason
    requisition.save(
        update_fields=["archived_at", "archived_by", "archive_reason", "updated_at"]
    )
    record_audit(
        action=AuditLog.Action.OTHER,
        module="configuration",
        request=request,
        instance=requisition,
        details=(
            f"Archived requisition under a {policy.retention_years}-year "
            "retention policy; linked records were preserved."
        ),
        changes=diff(before, snapshot(requisition)),
    )
    return requisition


@transaction.atomic
def restore_requisition(requisition_id, request):
    """Restore a soft-archived requisition; the audit trail is never removed."""

    from audit.models import AuditLog
    from audit.services import diff, record_audit, snapshot
    from rest_framework.exceptions import NotFound
    from requisitions.models import Requisition

    requisition = (
        Requisition.objects.select_for_update().filter(pk=requisition_id).first()
    )
    if requisition is None:
        raise NotFound("Requisition not found.")
    if requisition.archived_at is None:
        raise ValidationError({"detail": "This requisition is not archived."})

    from .archive_documents import move_request_documents

    move_request_documents(requisition, restore=True)
    before = snapshot(requisition)
    requisition.archived_at = None
    requisition.archived_by = None
    requisition.archive_reason = ""
    requisition.save(
        update_fields=["archived_at", "archived_by", "archive_reason", "updated_at"]
    )
    record_audit(
        action=AuditLog.Action.OTHER,
        module="configuration",
        request=request,
        instance=requisition,
        details="Restored an archived requisition and its linked records.",
        changes=diff(before, snapshot(requisition)),
    )
    return requisition


def get_setting(key, default=None, cast=True):
    """Return the value of a system setting (or ``default`` if missing)."""

    setting = SystemSetting.objects.filter(key=key).first()
    if setting is None:
        return default
    return setting.cast_value() if cast else setting.value


def configuration_overview():
    """Aggregate configured procurement configuration for the admin view."""

    settings_by_group = {}
    for setting in SystemSetting.objects.all():
        settings_by_group.setdefault(setting.group, []).append(setting)

    return {
        "settings": {
            group: [
                {
                    "key": s.key,
                    "label": s.label,
                    "value": "********" if s.is_secret else s.value,
                    "value_type": s.value_type,
                    "is_editable": s.is_editable,
                    "is_secret": s.is_secret,
                }
                for s in items
            ]
            for group, items in settings_by_group.items()
        },
        "counts": {
            "settings": SystemSetting.objects.count(),
            "procurement_rules": ProcurementRule.objects.count(),
            "approval_levels": ApprovalLevel.objects.count(),
            "approval_rules": ApprovalRule.objects.count(),
            "workflow_routes": WorkflowRoute.objects.count(),
            "escalation_rules": EscalationRule.objects.count(),
            "active_delegations": Delegation.objects.filter(is_active=True).count(),
        },
    }


# The workspace adapts existing domain models; it does not maintain copies of them.
SETTING_TABS = {
    "Catalogue rules",
    "Document templates",
    "Purchasing policies",
    "Budget controls",
    "Requisition controls",
    "Purchase orders & receipts",
    "Contracts",
    "Evaluation boards",
    "Emergency & exceptions",
    "Qualification",
    "RFQ rules",
    "Evaluation criteria",
    "Performance",
    "SAGE integration",
    "Documents & numbering",
    "Archive & retention",
    "Compliance controls",
}
WORKSPACE_TABS = SETTING_TABS | {
    "Schools & departments",
    "Cost centres",
    "Financial years",
    "Budget lines",
    "Sourcing thresholds",
    "Catalogue & categories",
    "Approval matrix",
    "Delegation",
    "Escalation",
    "Notifications",
    "Approval levels",
    "Notification delivery",
}
EFFECTIVE_STATE_TABS = WORKSPACE_TABS - {
    "Schools & departments", "Cost centres", "Financial years", "Budget lines",
}


def set_effective_state(tab, record, effective, existing, today=None):
    """Creation follows its date; only edits may explicitly disable a record."""
    if tab not in EFFECTIVE_STATE_TABS:
        return
    details = record.setdefault("details", {})
    disabled = (
        serializers.BooleanField().run_validation(
            details.get("manually_inactive", record.get("status") == "Inactive")
        )
        if existing
        else False
    )
    details.update(effective_from=effective.isoformat(), manually_inactive=disabled)
    record["status"] = (
        "Inactive"
        if disabled or effective > (today or organisation_today())
        else "Active"
    )


def _name(user):
    return (user.get_full_name() or user.get_username()) if user else "Unassigned"


def _row(
    instance,
    prefix,
    *,
    scope="All schools",
    owner="System Administrator",
    value="",
    **extra,
):
    return {
        "id": f"{prefix}:{instance.pk}",
        "name": instance.name,
        "scope": scope,
        "owner": owner,
        "added_by": (
            _name(instance.created_by)
            if getattr(instance, "created_by_id", None)
            else ""
        ),
        "value": value,
        "status": (
            "Active"
            if getattr(
                instance, "is_active", getattr(instance, "status", "Active") == "Active"
            )
            else "Inactive"
        ),
        **extra,
    }


def _add_configuration_creators(records):
    # Creation proposals identify the author, independently of the approving user.
    # Existing model creator fields take precedence; legacy proposals can be linked
    # by their unique record code or the immutable workspace setting key.
    codes = {
        (tab, row.get("kind"), row["code"]): row["id"]
        for tab, rows in records.items()
        for row in rows
        if row.get("code")
    }
    setting_ids = {
        setting.key: f"setting:{setting.pk}"
        for setting in SystemSetting.objects.filter(
            key__startswith="workspace.", is_secret=False
        ).only("pk", "key")
    }
    creators = {}
    states = {}
    for creation in (
        ConfigurationChange.objects.filter(status=ConfigurationChange.Status.APPROVED)
        .select_related("proposed_by")
        .order_by("reviewed_at", "pk")
    ):
        record = creation.record
        applied_id = record.get("_applied_record_id")
        if applied_id and creation.tab in EFFECTIVE_STATE_TABS:
            states[(creation.tab, applied_id)] = {
                "effective_from": creation.effective.isoformat(),
                "manually_inactive": bool(
                    record.get("details", {}).get("manually_inactive")
                ),
                "activation_error": record.get("_activation_error", ""),
            }
        if creation.before:
            continue
        record_id = record.get("_created_record_id")
        if not record_id and creation.tab == "Archive & retention":
            # Retention policies are addressed by their typed policy records.
            record_id = None
        if not record_id and creation.tab in SETTING_TABS and creation.tab != "Archive & retention":
            record_id = setting_ids.get(
                f"workspace.{slugify(creation.tab)}.{slugify(record.get('id', ''))}"
            )
        if not record_id and record.get("code"):
            record_id = codes.get((creation.tab, record.get("kind"), record["code"]))
        name = record.get("_added_by") or (
            _name(creation.proposed_by) if creation.proposed_by else ""
        )
        if record_id and name:
            creators.setdefault((creation.tab, record_id), name)
    for tab, rows in records.items():
        for row in rows:
            row["added_by"] = row.get("added_by") or creators.get((tab, row["id"]), "")
            if (tab, row["id"]) in states:
                row.setdefault("details", {}).update(states[(tab, row["id"])])


def _guard_pending_routing_change(tab, record, target, validated):
    if not target:
        return
    if tab == 'Approval levels':
        from approvals.views import level_has_pending_requests
        if level_has_pending_requests(target) and any(field in validated and validated[field] != getattr(target, field) for field in ('role', 'order', 'approval_limit', 'is_active')):
            raise ValidationError('This approval level is used by requests in progress. Create a new level for future routes.')
    if tab == 'Approval matrix':
        from requisitions.models import Requisition
        old = list(target.stages.order_by('order').values_list('name', 'order', 'approval_level_id', 'is_parallel', 'is_required'))
        new = [(s['name'], s['order'], s['approval_level'], s.get('is_parallel', False), s.get('is_required', True)) for s in record['details']['stages']]
        in_use = Requisition.objects.filter(workflow_route=target, status=Requisition.Status.SUBMITTED).exists()
        changed_type = any(field in validated and validated[field] != getattr(target, field) for field in ('is_emergency_path', 'is_exception_path'))
        if in_use and (old != new or changed_type or not validated.get('is_active', target.is_active)):
            raise ValidationError('This route has requests in progress. Create a new route for future requests instead.')


@transaction.atomic
def activate_due_configurations(today=None):
    """Activate approved rules before they are used by an API request."""
    from audit.models import AuditLog
    from audit.services import record_audit

    today = today or organisation_today()
    count = 0
    pending = (
        ConfigurationChange.objects.select_for_update()
        .filter(
            status=ConfigurationChange.Status.APPROVED,
            effective__lte=today,
            record__contains={"_activation_pending": True},
        )
        .order_by("pk")
    )
    for change in pending:
        list(FinancialYear.objects.select_for_update().values_list("pk", flat=True))
        identifier = change.record["_applied_record_id"]
        newer = ConfigurationChange.objects.filter(
            status=ConfigurationChange.Status.APPROVED,
            tab=change.tab,
            reviewed_at__gt=change.reviewed_at,
            record__contains={"_applied_record_id": identifier},
        ).exists()
        change.record["_activation_pending"] = False
        record = {
            key: value
            for key, value in change.record.items()
            if not key.startswith("_")
        }
        record["id"] = identifier
        try:
            target = _target(change.tab, record, lock=True)
        except ValidationError as error:
            change.record["_activation_error"] = str(error.detail)
            change.save(update_fields=["record", "updated_at"])
            continue
        if newer or _baseline(target) != change.record.get("_activation_baseline"):
            change.save(update_fields=["record", "updated_at"])
            continue
        record["status"] = "Active"
        try:
            prepare_workspace_change(change.tab, record)
            _, serializer_class = _binding(change.tab, record)
            serializer = serializer_class(
                target, data=_payload(change.tab, record, target)
            )
            serializer.is_valid(raise_exception=True)
            _guard_pending_routing_change(change.tab, record, target, serializer.validated_data)
            instance = serializer.save()
        except ValidationError as error:
            change.record["_activation_error"] = str(error.detail)
            record_audit(
                action=AuditLog.Action.CONFIGURE,
                module="configuration",
                instance=change,
                details=f"Activation blocked: {error.detail}",
                status="failed",
            )
        else:
            count += 1
            change.record["status"] = "Active"
            record_audit(
                action=AuditLog.Action.UPDATE,
                module="configuration",
                instance=instance,
                details="Activated on its approved effective date.",
            )
        change.save(update_fields=["record", "updated_at"])
    return count


ORGANISATION_TIME_ZONE = ZoneInfo("Africa/Kampala")


def organisation_today():
    return organisation_date(timezone.now())


def organisation_date(value):
    return timezone.localtime(value, ORGANISATION_TIME_ZONE).date()


def format_kampala_datetime(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, datetime):
        local = timezone.localtime(value, ORGANISATION_TIME_ZONE)
        return f"{local.day} {local:%B %Y, %H:%M} EAT"
    return f"{value.day} {value:%B %Y}"


def filter_organisation_dates(queryset, field, filters):
    if start := filters.get("date_from"):
        queryset = queryset.filter(**{
            f"{field}__gte": datetime.combine(start, time.min, ORGANISATION_TIME_ZONE),
        })
    if (end := filters.get("date_to")) and end < date.max:
        queryset = queryset.filter(**{
            f"{field}__lt": datetime.combine(end + timedelta(days=1), time.min, ORGANISATION_TIME_ZONE),
        })
    return queryset


@transaction.atomic
def activate_due_organisations(today=None):
    from departments.models import School, Department, CostCenter
    from audit.models import AuditLog
    from audit.services import record_audit

    today = today or organisation_today()
    count = 0
    for model in (School, Department, CostCenter):
        for record in model.objects.select_for_update().filter(activation_pending=True, effective_from__lte=today):
            record.is_active = True
            record.activation_pending = False
            record.save(update_fields=["is_active", "activation_pending", "updated_at"])
            record_audit(action=AuditLog.Action.UPDATE, module="departments", instance=record, details="Activated on its effective date.", changes={"is_active": {"from": False, "to": True}})
            count += 1
    return count


def workspace_data(financial_year_id=None, user=None):
    from audit.models import AuditLog
    from catalogue.models import CatalogueCategory
    from catalogue.availability import availability_data
    from departments.models import Campus, CostCenter, Department
    from .models import RetentionPolicy
    from notifications.models import (
        NotificationEvent,
        NotificationTemplate,
        NotificationRule,
    )

    years = FinancialYear.objects.all()
    if financial_year_id is not None:
        year = years.filter(pk=financial_year_id).first()
        if year is None:
            raise ValidationError({"financial_year": "Unknown financial year."})
    else:
        today = organisation_today()
        year = years.filter(
            start_date__lte=today, end_date__gte=today, is_closed=False
        ).first()
    activate_due_organisations()
    activate_due_configurations()
    campuses = list(Campus.objects.filter(Q(is_active=True) | Q(activation_pending=True)).select_related("owner", "created_by"))
    departments = list(Department.objects.select_related("head", "created_by").prefetch_related("campuses"))
    centres = list(CostCenter.objects.select_related("owner", "department", "created_by"))
    allocations = (
        {
            allocation.cost_center_id: allocation
            for allocation in BudgetAllocation.objects.filter(financial_year=year)
        }
        if year
        else {}
    )
    records = {tab: [] for tab in WORKSPACE_TABS}
    retention_labels = dict(RetentionPolicy.RecordType.choices)
    records["Archive & retention"] = [
        {
            "id": f"retention:{policy.pk}",
            "name": retention_labels.get(policy.record_type, policy.record_type),
            "scope": "All records",
            "owner": "System Administrator",
            "value": policy.description or f"Retain for {policy.retention_years} years after last activity.",
            "status": "Active" if policy.is_active else "Inactive",
            "details": {"record_type": policy.record_type, "retention_years": str(policy.retention_years)},
        }
        for policy in RetentionPolicy.objects.all()
    ]
    records["Schools & departments"] = [
        _row(
            c,
            "campus",
            scope=c.name,
            owner=_name(c.owner),
            value=c.address,
            kind="School",
            code=c.code,
            details={
                "owner_id": c.owner_id,
                "address": c.address,
                "phone": c.phone,
                "region": c.region,
                "school_type": c.school_type,
                "physical_campus": c.physical_campus_id,
                "added_by": _name(c.created_by) if c.created_by else "",
                "effective_from": str(c.effective_from) if c.effective_from else "",
                "created_at": c.created_at.isoformat(),
            },
        )
        for c in campuses
    ] + [
        _row(
            d,
            "department",
            scope=d.campus or "All schools",
            owner=_name(d.head),
            value=d.description,
            kind="Department",
            code=d.code,
            details={"head_id": d.head_id, "campus_ids": [campus.pk for campus in d.campuses.all()], "added_by": _name(d.created_by) if d.created_by else "", "effective_from": str(d.effective_from) if d.effective_from else ""},
        )
        for d in departments
    ]
    records["Cost centres"] = [
        _row(
            c,
            "costcenter",
            scope=c.campus or "All schools",
            owner=_name(c.owner),
            value=c.department.name,
            code=c.code,
            budget=float(allocations[c.pk].amount) if c.pk in allocations else None,
            reserved=None,
            spent=None,
            details={
                "department_id": c.department_id,
                "shared_department": not c.campus,
                "owner_id": c.owner_id,
                "financial_year_id": year.pk if year else None,
                "allocation_id": allocations[c.pk].pk if c.pk in allocations else None,
                "added_by": _name(c.created_by) if c.created_by else "",
                "effective_from": str(c.effective_from) if c.effective_from else "",
            },
        )
        for c in centres
    ]
    records["Financial years"] = [
        _row(
            y,
            "year",
            value=f"{y.start_date} – {y.end_date}",
            status="Closed" if y.is_closed else "Active",
            details={
                "start_date": str(y.start_date),
                "end_date": str(y.end_date),
                "is_closed": y.is_closed,
            },
        )
        for y in years
    ]
    records["Budget lines"] = (
        [
            _row(
                line,
                "budgetline",
                scope=line.allocation.cost_center.campus or "All schools",
                owner=_name(line.allocation.cost_center.owner),
                code=line.code,
                value=f"{line.allocation.cost_center.code} · GL {line.gl_code} · UGX {line.amount:,.2f}",
                budget=float(line.amount),
                details={"allocation_id": line.allocation_id, "gl_code": line.gl_code},
            )
            for line in BudgetLine.objects.filter(
                allocation__financial_year=year
            ).select_related("allocation__cost_center__owner")
        ]
        if year
        else []
    )
    records["Sourcing thresholds"] = [
        _row(
            rule,
            "procurement",
            value=rule.get_procurement_method_display(),
            code=rule.code,
            min=float(rule.min_amount),
            max=float(rule.max_amount) if rule.max_amount is not None else None,
            quotes=rule.minimum_quotes,
            method=rule.procurement_method,
            details={
                "requires_rfq": rule.requires_rfq,
                "requires_board_approval": rule.requires_board_approval,
            },
        )
        for rule in ProcurementRule.objects.all()
    ]
    records["Catalogue & categories"] = [
        _row(
            category,
            "category",
            code=category.code,
            value=category.description,
            details={
                "type": category.type,
                "availability": availability_data(category),
                "school_types": category.school_types,
                "reviewer_category": category.reviewer_category_id,
            },
        )
        for category in CatalogueCategory.objects.prefetch_related('availability')
    ]
    from catalogue.models import ReviewerCategory
    records["Reviewer category options"] = [
        _row(category, "reviewercategory", owner=category.department.name)
        for category in ReviewerCategory.objects.filter(
            department__is_active=True, department__activation_pending=False,
        ).select_related("department")
    ]
    records["Approval matrix"] = [
        _row(
            route,
            "route",
            code=route.code,
            value=route.description,
            owner=" → ".join(
                stage.approval_level.role
                for stage in route.stages.all()
                if stage.approval_level
            )
            or "Unassigned",
            details={
                "requisition_type": route.requisition_type,
                "is_emergency_path": route.is_emergency_path,
                "is_exception_path": route.is_exception_path,
                "selection_priority": route.selection_priority,
                "requester_role": route.requester_role,
                "requester_department": route.requester_department_id,
                "stages": [
                    {
                        "name": stage.name,
                        "order": stage.order,
                        "approval_level": stage.approval_level_id,
                        "is_parallel": stage.is_parallel,
                        "is_required": stage.is_required,
                    }
                    for stage in route.stages.all()
                ],
            },
        )
        for route in WorkflowRoute.objects.prefetch_related("stages__approval_level")
    ]
    records["Delegation"] = [
        {
            "id": f"delegation:{d.pk}",
            "name": f"{_name(d.delegator)} absence cover",
            "scope": d.scope or "All schools",
            "owner": _name(d.delegator),
            "value": f"{_name(d.delegate)} · {d.start_date} – {d.end_date}",
            "status": "Active" if d.is_active else "Inactive",
            "details": {
                "delegator_id": d.delegator_id,
                "delegate_id": d.delegate_id,
                "start_date": str(d.start_date),
                "end_date": str(d.end_date),
                "reason": d.reason,
            },
        }
        for d in Delegation.objects.select_related("delegator", "delegate")
    ]
    records["Escalation"] = [
        _row(
            rule,
            "escalation",
            scope=rule.scope or 'All schools',
            owner=rule.escalate_to_role or "Unassigned",
            value=rule.description,
            deadline=rule.escalate_after_hours,
            details={
                "route_id": rule.route_id,
                "approval_level_id": rule.approval_level_id,
                "notify_delegator": rule.notify_delegator,
                "transfer_approval": rule.transfer_approval,
            },
        )
        for rule in EscalationRule.objects.all()
    ]
    records["Notifications"] = [
        _row(
            template,
            "template",
            value=template.body_template,
            details={
                "event": template.event,
                "channel": template.channel,
                "subject": template.subject_template,
                "body": template.body_template,
            },
        )
        for template in NotificationTemplate.objects.all()
    ]
    records["Approval levels"] = [
        _row(
            level,
            "level",
            owner=level.role,
            value=level.description,
            details={"order": level.order, "role": level.role},
        )
        for level in ApprovalLevel.objects.all()
    ]
    records["Notification delivery"] = [
        _row(
            rule,
            "notificationrule",
            value=rule.recipient_roles,
            details={
                "event": rule.event,
                "template_id": rule.template_id,
                "recipient_roles": rule.recipient_roles,
            },
        )
        for rule in NotificationRule.objects.all()
    ]
    for setting in SystemSetting.objects.filter(
        key__startswith="workspace.", is_secret=False
    ):
        content = setting.cast_value()
        if not isinstance(content, dict) or content.get("tab") not in SETTING_TABS:
            continue
        record = dict(content.get("record", {}))
        record.update(
            id=f"setting:{setting.pk}",
            status="Inactive" if record.get("status") == "Inactive" else "Active",
        )
        records[content["tab"]].append(record)
    records["Role references"] = [
        {
            "id": str(group.pk),
            "name": group.name,
            "scope": "All schools",
            "owner": "Shared authentication",
            "value": ", ".join(group.permissions.values_list("name", flat=True)),
            "status": "Read only",
        }
        for group in Group.objects.prefetch_related("permissions")
    ]
    users = list(
        get_user_model().objects.filter(is_active=True).prefetch_related("groups")
    )
    records["User references"] = [
        {
            "id": str(u.pk),
            "name": _name(u),
            "scope": "All schools",
            "owner": "Shared authentication",
            "value": ", ".join(g.name for g in u.groups.all()),
            "status": "Read only",
        }
        for u in users
    ]
    records["Permissions"] = records["Role references"]
    _add_configuration_creators(records)
    changes = ConfigurationChange.objects.select_related("proposed_by", "reviewed_by")
    from .serializers import ConfigurationChangeSerializer

    return {
        "records": records,
        "today": str(organisation_today()),
        "current_user_name": _name(user) if user and user.is_authenticated else "",
        "schools": [
            {
                "id": c.name,
                "record_id": f"campus:{c.pk}",
                "name": c.name,
                "code": c.code,
                "address": c.address,
                "departments": [
                    {
                        "id": f"department:{d.pk}",
                        "name": d.name,
                        "head": _name(d.head),
                        "centres": [
                            centre.code
                            for centre in centres
                            if centre.department_id == d.pk and (not centre.campus or centre.campus == c.name)
                        ],
                    }
                    for d in departments
                    if d.campus == c.name or any(campus.pk == c.pk for campus in d.campuses.all())
                ],
            }
            for c in campuses
        ],
        "changes": ConfigurationChangeSerializer(changes, many=True, context={"user": user}).data,
        "financial_year": (
            {"id": year.pk, "name": year.name, "is_closed": year.is_closed}
            if year
            else None
        ),
        "summary": {
            "organisational_units": len(campuses),
            "allocation": str(
                sum((a.amount for a in allocations.values()), Decimal("0"))
            ),
            "drafts": changes.filter(status="Draft").count(),
            "pending_review": changes.filter(status="Pending review").count(),
        },
        "users": [{"id": u.pk, "name": _name(u)} for u in users],
        "approval_levels": list(
            ApprovalLevel.objects.filter(is_active=True).values("id", "name", "role")
        ),
        "approval_required_tabs": sorted(APPROVAL_REQUIRED_TABS),
        "notification_events": [
            {"id": code, "name": label} for code, label in NotificationEvent.choices
        ],
        "audit": [
            {
                "id": str(log.pk),
                "action": log.action,
                "name": log.object_repr,
                "details": log.details,
                "actor": _name(log.actor),
                "date": log.created_at.isoformat(),
            }
            for log in AuditLog.objects.filter(module="configuration").select_related(
                "actor"
            )[:100]
        ],
        "current_user_id": user.pk if user and user.is_authenticated else None,
        "open_access": settings.PMS_OPEN_ACCESS,
    }


def _binding(tab, record):
    from catalogue.serializers import CatalogueCategorySerializer
    from departments.serializers import (
        CampusSerializer,
        CostCenterSerializer,
        DepartmentSerializer,
    )
    from notifications.serializers import (
        NotificationTemplateSerializer,
        NotificationRuleSerializer,
    )
    from approvals.serializers import DelegationSerializer, ApprovalLevelSerializer
    from .serializers import (
        FinancialYearSerializer,
        BudgetLineSerializer,
        ProcurementRuleSerializer,
        WorkflowRouteSerializer,
        EscalationRuleSerializer,
        SystemSettingSerializer,
        RetentionPolicySerializer,
    )

    if tab == "Archive & retention":
        return "retention", RetentionPolicySerializer

    bindings = {
        "Schools & departments": (
            ("campus", CampusSerializer)
            if record.get("kind") == "School"
            else ("department", DepartmentSerializer)
        ),
        "Cost centres": ("costcenter", CostCenterSerializer),
        "Financial years": ("year", FinancialYearSerializer),
        "Budget lines": ("budgetline", BudgetLineSerializer),
        "Sourcing thresholds": ("procurement", ProcurementRuleSerializer),
        "Catalogue & categories": ("category", CatalogueCategorySerializer),
        "Approval matrix": ("route", WorkflowRouteSerializer),
        "Delegation": ("delegation", DelegationSerializer),
        "Escalation": ("escalation", EscalationRuleSerializer),
        "Notifications": ("template", NotificationTemplateSerializer),
        "Approval levels": ("level", ApprovalLevelSerializer),
        "Notification delivery": ("notificationrule", NotificationRuleSerializer),
    }
    if tab in SETTING_TABS:
        return "setting", SystemSettingSerializer
    if tab not in bindings:
        raise ValidationError(
            {"tab": "This configuration area is unknown or read-only."}
        )
    return bindings[tab]


def _target(tab, record, lock=False):
    prefix, serializer = _binding(tab, record)
    identifier = record.get("id", "")
    if ":" not in identifier:
        return None
    kind, pk = identifier.split(":", 1)
    if kind != prefix or not pk.isdigit():
        raise ValidationError(
            {"record": "The record does not belong to this configuration area."}
        )
    queryset = serializer.Meta.model.objects.all()
    if lock:
        queryset = queryset.select_for_update()
    target = queryset.filter(pk=pk).first()
    if target is None:
        raise ValidationError({"record": "The original record no longer exists."})
    if prefix == "setting":
        if (
            target.is_secret
            or not target.key.startswith("workspace.")
            or target.cast_value().get("tab") != tab
        ):
            raise ValidationError(
                {"record": "This setting is not managed by this workspace."}
            )
    elif prefix == "retention":
        if target.record_type != record.get("details", {}).get("record_type"):
            raise ValidationError({"record": "This retention policy does not match the selected record type."})
    return target


def _baseline(instance):
    from audit.services import snapshot

    if instance is None:
        return {}
    result = snapshot(instance)
    if instance._meta.model_name == "department":
        result["campus_ids"] = sorted(instance.campuses.values_list("pk", flat=True))
    if instance._meta.model_name == "costcenter":
        result["allocations"] = [
            snapshot(a) for a in instance.budget_allocations.order_by("pk")
        ]
    if isinstance(instance, WorkflowRoute):
        result["stages"] = [snapshot(stage) for stage in instance.stages.all()]
    return result


def _payload(tab, record, target):
    details = record.get("details", {})
    base = {"name": record["name"], "is_active": record.get("status") != "Inactive"}
    scope = "" if record["scope"] == "All schools" else record["scope"]
    prefix, _ = _binding(tab, record)
    if prefix in {"campus", "department", "costcenter"} and details.get("effective_from"):
        base["effective_from"] = details["effective_from"]
    if prefix == "campus":
        return {
            **base,
            "code": record.get("code", ""),
            "address": record["value"],
            "owner_id": details.get("owner_id"),
            "region": details.get("region", ""),
            "school_type": details.get("school_type", ""),
            **({"physical_campus": details["physical_campus"]} if "physical_campus" in details else {}),
            "phone": details.get("phone", ""),
        }
    if prefix == "department":
        return {
            **base,
            "code": record.get("code", ""),
            "campus": scope,
            "head_id": details.get("head_id"),
            "description": record["value"],
            **({"campus_ids": details["campus_ids"]} if details.get("campus_ids") is not None else {}),
        }
    if prefix == "costcenter":
        return {
            **base,
            "code": record.get("code", ""),
            "campus": "" if details.get("shared_department") else scope,
            "department_id": details.get("department_id"),
            "owner_id": details.get("owner_id"),
        }
    if prefix == "year":
        return {
            "name": record["name"],
            "start_date": details.get("start_date"),
            "end_date": details.get("end_date"),
            "is_closed": details.get("is_closed", False),
        }
    if prefix == "budgetline":
        return {
            "name": record["name"],
            "code": record.get("code", ""),
            "allocation": details.get("allocation_id"),
            "gl_code": details.get("gl_code", ""),
            "amount": record.get("budget"),
        }
    if prefix == "procurement":
        return {
            **base,
            "code": record.get("code", ""),
            "description": record["value"],
            "procurement_method": record.get("method", "direct"),
            "min_amount": record.get("min", 0),
            "max_amount": record.get("max"),
            "minimum_quotes": record.get("quotes", 1),
            "requires_rfq": details.get("requires_rfq", record.get("method") == "rfq"),
            "requires_board_approval": details.get("requires_board_approval", False),
        }
    if prefix == "category":
        return {
            "name": record["name"],
            "status": "Active" if base["is_active"] else "Inactive",
            "code": record.get("code", ""),
            "type": details.get("type", "goods").title(),
            **({'availability': details['availability']} if 'availability' in details else {}),
            **({'school_types': details['school_types']} if 'school_types' in details else {}),
            "reviewer_category": details.get("reviewer_category") or None,
            "description": record["value"],
        }
    if prefix == "route":
        return {
            **base,
            "code": record.get("code", ""),
            "description": record["value"],
            "requisition_type": details.get("requisition_type", "any"),
            "is_emergency_path": details.get("is_emergency_path", False),
            "is_exception_path": details.get("is_exception_path", False),
            "selection_priority": details.get("selection_priority", 1000),
            "requester_role": details.get("requester_role", ""),
            "requester_department": details.get("requester_department"),
        }
    if prefix == "delegation":
        return {
            "delegator": details.get("delegator_id"),
            "delegate": details.get("delegate_id"),
            "scope": scope,
            "start_date": details.get("start_date"),
            "end_date": details.get("end_date"),
            "reason": details.get("reason", record["value"]),
            "is_active": base["is_active"],
        }
    if prefix == "escalation":
        return {
            **base,
            "scope": scope,
            "transfer_approval": details.get("transfer_approval", True),
            "route": details.get("route_id"),
            "approval_level": details.get("approval_level_id"),
            "escalate_after_hours": record.get("deadline", 24),
            "escalate_to_role": record["owner"],
            "notify_delegator": details.get("notify_delegator", True),
            "description": record["value"],
        }
    if prefix == "template":
        return {
            **base,
            "event": details.get("event"),
            "channel": details.get("channel", "in_app"),
            "subject_template": details.get("subject", ""),
            "body_template": record["value"],
        }
    if prefix == "level":
        return {
            **base,
            "role": record["owner"],
            "order": details.get("order", 1),
            "description": record["value"],
        }
    if prefix == "notificationrule":
        return {
            **base,
            "event": details.get("event"),
            "template": details.get("template_id"),
            "recipient_roles": record["value"],
        }
    if prefix == "retention":
        if not target:
            record_type = details.get("record_type")
            if record_type not in dict(RetentionPolicy.RecordType.choices):
                raise ValidationError({"record_type": "Choose a supported document record type."})
            if RetentionPolicy.objects.filter(record_type=record_type).exists():
                raise ValidationError({"record_type": "A retention policy already exists for this record type."})
        return {
            "record_type": details.get("record_type"),
            "retention_years": details.get("retention_years"),
            "is_active": record.get("status") != "Inactive",
            "description": record.get("value", ""),
        }
    key = target.key if target and prefix == "setting" else f"workspace.{slugify(tab)}.{slugify(record['id'])}"
    return {
        "key": key,
        "label": record["name"],
        "value_type": "json",
        "group": "procurement",
        "value": json.dumps({"tab": tab, "record": record}),
        "is_editable": True,
        "is_secret": False,
    }


def prepare_workspace_change(tab, record, lock=False):
    """Validate against the same serializers used by existing domain APIs."""
    target = _target(tab, record, lock=lock)
    _, serializer_class = _binding(tab, record)
    payload = _payload(tab, record, target)
    serializer = serializer_class(target, data=payload)
    serializer.is_valid(raise_exception=True)
    if tab == "Sourcing thresholds" and payload["is_active"]:
        minimum = Decimal(str(payload["min_amount"]))
        maximum = (
            Decimal(str(payload["max_amount"]))
            if payload["max_amount"] is not None
            else None
        )
        if maximum is not None and maximum <= minimum:
            raise ValidationError(
                {"max": "The upper bound must be greater than the lower bound."}
            )
        rules = ProcurementRule.objects.filter(is_active=True).exclude(
            pk=target.pk if target else None
        )
        rules = rules.filter(Q(max_amount__isnull=True) | Q(max_amount__gt=minimum))
        if maximum is not None:
            rules = rules.filter(min_amount__lt=maximum)
        if rules.exists():
            raise ValidationError(
                {"min": "This sourcing band overlaps an active rule."}
            )
    if tab == "Cost centres" and record.get("budget") is not None:
        year = serializers.PrimaryKeyRelatedField(
            queryset=FinancialYear.objects.filter(is_closed=False)
        ).run_validation(record.get("details", {}).get("financial_year_id"))
        if target:
            allocation = BudgetAllocation.objects.filter(
                cost_center=target, financial_year=year
            ).first()
            if allocation:
                from .serializers import BudgetAllocationSerializer

                allocation_serializer = BudgetAllocationSerializer(
                    allocation, data={"amount": record["budget"]}, partial=True
                )
                allocation_serializer.is_valid(raise_exception=True)
    if tab == "Approval matrix":
        from .serializers import WorkspaceStageSerializer

        stages = WorkspaceStageSerializer(
            data=record.get("details", {}).get("stages", []),
            many=True,
            allow_empty=False,
        )
        stages.is_valid(raise_exception=True)
        values = list(stages.data)
        if len({stage["order"] for stage in values}) != len(values):
            raise ValidationError({"stages": "Approval stage orders must be unique."})
        record.setdefault("details", {})["stages"] = values
    if tab == "Delegation":
        if (
            not serializer.validated_data["delegator"].is_active
            or not serializer.validated_data["delegate"].is_active
        ):
            raise ValidationError({"delegate": "Delegation requires active users."})
    if tab in SETTING_TABS and tab != "Archive & retention":
        _validate_policy(tab, record.get("details", {}))
    return _baseline(target)


def _validate_policy(tab, details):
    if tab == "Document templates":
        from .models import DocumentTemplateFile

        serializers.ChoiceField(
            choices=["purchase_order", "receipt", "contract"]
        ).run_validation(details.get("document_type"))
        asset_id = serializers.IntegerField(min_value=1).run_validation(
            details.get("file_id")
        )
        asset = DocumentTemplateFile.objects.filter(pk=asset_id).first()
        if not asset:
            raise ValidationError({"file": "Upload a Word or PDF template."})
        from .document_templates import FIELDS, RECEIPT_FIELDS

        allowed = (
            set(FIELDS)
            if details["document_type"] == "receipt"
            else set(FIELDS) - RECEIPT_FIELDS
        )
        if set(asset.fields) - allowed:
            raise ValidationError(
                {"file": "This file contains fields for a different document type."}
            )
        details.update(filename=asset.original_name, fields=asset.fields)
    if tab == "Evaluation criteria" or "weights" in details:
        weights = serializers.ListField(
            child=serializers.DictField(), allow_empty=False
        ).run_validation(details.get("weights", []))
        for weight in weights:
            weight["name"] = serializers.CharField(max_length=150).run_validation(
                weight.get("name")
            )
            weight["id"] = serializers.CharField(max_length=100).run_validation(
                weight.get("id", slugify(weight["name"]))
            )
            weight["weight"] = serializers.IntegerField(
                min_value=0, max_value=100
            ).run_validation(weight.get("weight"))
        if sum(weight["weight"] for weight in weights) != 100:
            raise ValidationError({"weights": "Evaluation weights must total 100%."})
        details["weights"] = weights
    limits = {
        "warning": (1, 100),
        "scorePass": (0, 100),
        "expiryDays": (1, 3650),
        "quorum": (2, 100),
    }
    for key, (minimum, maximum) in limits.items():
        if key in details:
            details[key] = serializers.IntegerField(
                min_value=minimum, max_value=maximum
            ).run_validation(details[key])
    for key in [
        "reserveAtSubmission",
        "blockInsufficient",
        "releaseOnCancellation",
        "independentTransfer",
        "bankReview",
        "blockExpired",
        "coi",
    ]:
        if key in details:
            details[key] = serializers.BooleanField().run_validation(details[key])
    if "safeguards" in details:
        details["safeguards"] = serializers.ListField(
            child=serializers.BooleanField(), min_length=4, max_length=4
        ).run_validation(details["safeguards"])
    if "requirements" in details:
        requirements = serializers.ListField(
            child=serializers.DictField()
        ).run_validation(details["requirements"])
        for requirement in requirements:
            requirement["name"] = serializers.CharField(max_length=150).run_validation(
                requirement.get("name")
            )
            requirement["id"] = serializers.CharField(max_length=100).run_validation(
                requirement.get("id", slugify(requirement["name"]))
            )
            requirement["reviewer"] = serializers.CharField(
                max_length=150
            ).run_validation(requirement.get("reviewer", "Procurement"))
            for key in ["required", "expiry"]:
                requirement[key] = serializers.BooleanField().run_validation(
                    requirement.get(key, False)
                )
        details["requirements"] = requirements
    for key in [
        "id",
        "name",
        "owner",
        "scope",
        "status",
        "reviewFrequency",
        "competitionMethod",
        "remediation",
        "exceptionAuthority",
    ]:
        if key in details:
            details[key] = serializers.CharField(
                max_length=2000, allow_blank=True
            ).run_validation(details[key])


APPROVAL_REQUIRED_TABS = frozenset({
    "Catalogue & categories", "Schools & departments", "Cost centres", "Budget lines",
})


def configuration_requires_approval(tab):
    return tab in APPROVAL_REQUIRED_TABS


def configuration_reviewers(change):
    """Resolve real recipients from the proposal's school assignments."""
    User = get_user_model()
    if change.tab == "Catalogue & categories":
        from catalogue.services import finance_users
        return finance_users().exclude(pk=change.proposed_by_id)
    if change.tab in {"Cost centres", "Budget lines"}:
        from requisitions.services import is_budget_holder
        details = change.record.get("details", {})
        if change.tab == "Budget lines":
            allocation = BudgetAllocation.objects.select_related("cost_center__owner").filter(pk=details.get("allocation_id")).first()
            owner = allocation.cost_center.owner if allocation else None
        else:
            owner_id = details.get("owner_id")
            owner = User.objects.filter(pk=owner_id).first()
        if not is_budget_holder(owner):
            raise ValidationError({"approval": "Assign an active Budget Holder to this cost centre before sending."})
        if owner.pk == change.proposed_by_id:
            raise ValidationError({"approval": "The assigned Budget Holder cannot approve their own change."})
        change.record["owner"] = _name(owner)
        return User.objects.filter(pk=owner.pk)
    if change.tab != "Schools & departments":
        return User.objects.none()
    if change.record.get("kind") == "School":
        return User.objects.filter(
            is_active=True, groups__name__iregex=r"^(cfo|chief financial officer)$"
        ).exclude(pk=change.proposed_by_id).distinct()
    from departments.models import School
    details = change.record.get("details", {})
    school_ids = details.get("campus_ids", [])
    schools = School.objects.filter(pk__in=school_ids) if school_ids else School.objects.filter(name=change.record.get("scope"))
    if not schools.exists() or schools.filter(Q(owner__isnull=True) | Q(owner__is_active=False)).exists():
        raise ValidationError({"school": "Assign a head to every selected school before sending its department for approval."})
    if schools.filter(owner_id=change.proposed_by_id).exists():
        raise ValidationError({"school": "A department must be sent by someone other than its approving head of school."})
    return User.objects.filter(is_active=True, pk__in=schools.values_list("owner_id", flat=True))


def can_review_configuration(change, user):
    if not user or not user.is_authenticated or not user.is_active or change.status != ConfigurationChange.Status.PENDING:
        return False
    if change.proposed_by_id == user.pk or change.approvals.filter(pk=user.pk).exists():
        return False
    if not configuration_requires_approval(change.tab):
        return False
    if change.tab == "Catalogue & categories" or change.required_reviewers.exists():
        return any(actor.pk == user.pk for _, actor, _ in configuration_cover(change))
    return False


def configuration_cover(change):
    if change.tab == "Catalogue & categories":
        # Do not trust stale required_reviewers or transfer this Finance-only
        # decision to an account without current Finance authority.
        from catalogue.services import finance_cover
        return finance_cover(change.proposed_by_id, excluded=change.approvals.values_list('pk', flat=True))
    from approvals.routing import covered_assignments
    return covered_assignments(change.required_reviewers.exclude(pk__in=change.approvals.values_list('pk', flat=True)),
        school=change.record.get('scope', ''), area='configuration', excluded=[change.proposed_by_id])


def assign_configuration_reviewers(change):
    from notifications.services import notify_user
    from notifications.models import NotificationEvent
    reviewers = list(configuration_reviewers(change))
    if not reviewers:
        route = "Chief Financial Officer" if change.record.get("kind") == "School" else "reviewer"
        raise ValidationError({"approval": f"No active {route} is assigned. Configure the approver before sending."})
    change.required_reviewers.set(reviewers)
    from approvals.routing import covered_reviewers
    if change.tab == "Catalogue & categories":
        recipients = {actor.pk: actor for _, actor, _ in configuration_cover(change)}.values()
    else:
        recipients = covered_reviewers(reviewers, school=change.record.get('scope', ''), area='configuration', excluded=[change.proposed_by_id])
    for reviewer in recipients:
        notify_user(reviewer, event=NotificationEvent.APPROVAL_REQUEST,
                    title=f"{change.record.get('kind', 'Configuration')} approval required",
                    message=f"{change.record['name']} has been sent for your approval. Effective date: {change.effective}.",
                    related=change, deduplication_key=f"configuration-review:{change.pk}")


@transaction.atomic
def review_configuration_change(change_id, action, request, note=""):
    from audit.models import AuditLog
    from audit.services import (
        record_audit,
        audited_create,
        audited_update,
        notify_config_change,
    )

    change = (
        ConfigurationChange.objects.select_for_update().filter(pk=change_id).first()
    )
    if change is None:
        from rest_framework.exceptions import NotFound

        raise NotFound("Configuration change not found.")
    user = request.user
    if not user.is_authenticated:
        raise PermissionDenied(
            "Sign in before submitting or reviewing a configuration change."
        )
    direct_apply = action in {"submit", "apply"} and not configuration_requires_approval(change.tab)
    if action == "apply" and not direct_apply:
        raise PermissionDenied("This change needs approval from its assigned reviewer.")
    if direct_apply:
        if not acts_as_admin(user):
            raise PermissionDenied("Only a system administrator may apply this change.")
        if change.status not in {ConfigurationChange.Status.DRAFT, ConfigurationChange.Status.PENDING}:
            raise ValidationError("This change has already been decided.")
        action = "apply"
    if action == "submit":
        if change.status != ConfigurationChange.Status.DRAFT:
            raise ValidationError("Only a draft can be submitted.")
        if change.proposed_by_id != user.pk and not user.is_superuser:
            raise PermissionDenied("Only the proposer may submit this draft.")
        prepare_workspace_change(change.tab, change.record)
        change.status = ConfigurationChange.Status.PENDING
        assign_configuration_reviewers(change)
    else:
        if not direct_apply and change.status != ConfigurationChange.Status.PENDING:
            raise ValidationError("Only a pending change can be reviewed.")
        if not direct_apply and not can_review_configuration(change, user):
            raise PermissionDenied("Only an assigned approver may review this proposal.")
        if action == "reject" and not note.strip():
            raise ValidationError({"note": "Explain why this proposal was rejected."})
        if action in {"approve", "apply"}:
            if not direct_apply:
                from approvals.routing import record_cover
                assignments = configuration_cover(change)
                record_cover(request, change, assignments)
                principal = next((principal for principal, actor, _ in assignments if actor.pk == user.pk), None)
                change.approvals.add(user)
                if principal:
                    change.approvals.add(principal)
            else:
                change.required_reviewers.clear()
            if (change.tab == "Schools & departments" and change.record.get("kind") == "Department"
                    and change.required_reviewers.exclude(pk__in=change.approvals.values_list("pk", flat=True)).exists()):
                from notifications.models import Notification
                Notification.objects.filter(recipient=user, related_type=change._meta.label, related_id=str(change.pk), resolved_at__isnull=True).update(resolved_at=timezone.now())
                record_audit(action=AuditLog.Action.CONFIGURE, module="configuration", request=request,
                             instance=change, details=f"Head of school approved; awaiting the other assigned heads. {note}".strip())
                return change
            if change.effective > organisation_today() and change.tab not in EFFECTIVE_STATE_TABS | {"Schools & departments", "Cost centres"}:
                raise ValidationError(
                    {
                        "effective": "This proposal cannot be activated before its effective date."
                    }
                )
            # Serialize all workspace releases before checking cross-record financial limits.
            list(FinancialYear.objects.select_for_update().values_list("pk", flat=True))
            target = _target(change.tab, change.record, lock=True)
            current_baseline = _baseline(target)
            for field in ("created_by", "effective_from", "activation_pending"):
                if field not in change.before and not current_baseline.get(field):
                    current_baseline.pop(field, None)
            if (
                target and target._meta.model_name == "department"
                and "campus_ids" not in change.before
            ):
                # Existing proposals predate the relation; accept only the
                # single-school assignment inferred by the data migration.
                inferred = sorted(
                    target.campuses.filter(name=change.before.get("campus", ""))
                    .values_list("pk", flat=True)
                )
                if current_baseline.get("campus_ids") == inferred:
                    current_baseline.pop("campus_ids", None)
            if current_baseline != change.before:
                raise ValidationError(
                    "The underlying record changed. Create a new proposal from the current record."
                )
            if change.tab in {"Schools & departments", "Cost centres"}:
                change.record.setdefault("details", {})["effective_from"] = change.effective.isoformat()
            set_effective_state(change.tab, change.record, change.effective, bool(target))
            prepare_workspace_change(change.tab, change.record)
            _, serializer_class = _binding(change.tab, change.record)
            serializer = serializer_class(
                target, data=_payload(change.tab, change.record, target)
            )
            serializer.is_valid(raise_exception=True)
            _guard_pending_routing_change(change.tab, change.record, target, serializer.validated_data)
            if change.tab == "Schools & departments":
                serializer.validated_data.update(is_active=True, activation_pending=False)
            instance = (
                audited_update(serializer, request, "configuration")
                if target
                else audited_create(serializer, request, "configuration", **({"created_by": change.proposed_by} if change.tab in {"Schools & departments", "Cost centres"} else {}))
            )
            if change.tab == "Archive & retention":
                change.record["_created_record_id"] = f"retention:{instance.pk}"
            if change.tab == "Cost centres" and change.record.get("budget") is not None:
                from .serializers import BudgetAllocationSerializer

                year_id = change.record["details"]["financial_year_id"]
                allocation = (
                    BudgetAllocation.objects.select_for_update()
                    .filter(cost_center=instance, financial_year_id=year_id)
                    .first()
                )
                budget = BudgetAllocationSerializer(
                    allocation,
                    data={
                        "cost_center": instance.pk,
                        "financial_year": year_id,
                        "amount": change.record["budget"],
                    },
                )
                budget.is_valid(raise_exception=True)
                (
                    audited_update(budget, request, "configuration")
                    if allocation
                    else audited_create(budget, request, "configuration")
                )
            if change.tab == "Approval matrix":
                from .models import WorkflowRouteStage
                existing = list(instance.stages.order_by('order').values_list('name', 'order', 'approval_level_id', 'is_parallel', 'is_required'))
                proposed = [(s['name'], s['order'], s['approval_level'], s.get('is_parallel', False), s.get('is_required', True)) for s in change.record['details']['stages']]
                if existing != proposed:
                    instance.stages.all().delete()
                    for stage in change.record["details"]["stages"]:
                        WorkflowRouteStage.objects.create(route=instance, name=stage["name"], order=stage["order"], approval_level_id=stage["approval_level"], is_parallel=stage.get("is_parallel", False), is_required=stage.get("is_required", True))
            if (
                change.tab == "Schools & departments"
                and change.record.get("kind") == "School"
                and target
                and change.before["name"] != instance.name
            ):
                from departments.models import Department, CostCenter

                Department.objects.filter(campus=change.before["name"]).update(
                    campus=instance.name
                )
                CostCenter.objects.filter(campus=change.before["name"]).update(
                    campus=instance.name
                )
            notify_config_change(instance, "updated" if target else "created")
            if not target:
                prefix, _ = _binding(change.tab, change.record)
                change.record["_created_record_id"] = f"{prefix}:{instance.pk}"
                change.record["_added_by"] = (
                    _name(change.proposed_by) if change.proposed_by else ""
                )
            if change.tab in EFFECTIVE_STATE_TABS:
                prefix, _ = _binding(change.tab, change.record)
                change.record["_applied_record_id"] = f"{prefix}:{instance.pk}"
                change.record["_activation_pending"] = (
                    change.effective > organisation_today()
                    and not change.record.get("details", {}).get("manually_inactive")
                )
                if change.record["_activation_pending"]:
                    change.record["_activation_baseline"] = _baseline(instance)
            change.status = ConfigurationChange.Status.APPROVED
        else:
            change.status = ConfigurationChange.Status.REJECTED
            if not change.before:
                change.record["code"] = ""
            change.approvals.clear()
        change.reviewed_by = None if direct_apply else user
        change.review_note = note
        change.reviewed_at = timezone.now()
    change.save()
    if change.status in {ConfigurationChange.Status.APPROVED, ConfigurationChange.Status.REJECTED}:
        from notifications.models import Notification, NotificationEvent
        from notifications.services import notify_user
        Notification.objects.filter(related_type=change._meta.label, related_id=str(change.pk), resolved_at__isnull=True).update(resolved_at=timezone.now())
        if change.proposed_by:
            notify_user(change.proposed_by, event=NotificationEvent.GENERAL,
                        title=f"{change.record.get('kind', 'Configuration')} {'saved' if direct_apply else change.status.lower()}",
                        message=f"{change.record['name']} was {'saved' if direct_apply else change.status.lower()}. {note}".strip(), related=change)
    record_audit(
        action=AuditLog.Action.CONFIGURE,
        module="configuration",
        request=request,
        instance=change,
        details="Configuration saved directly by administrator." if direct_apply else f"Configuration proposal {change.status.lower()}.",
    )
    return change


def simulate_route(data):
    """Read-only trace using the database's active sourcing rules and routes."""
    amount = data["amount"]
    available = data.get("available")
    if data.get("cost_center_id"):
        allocation = BudgetAllocation.objects.filter(
            cost_center_id=data["cost_center_id"],
            financial_year_id=data.get("financial_year_id"),
            financial_year__is_closed=False,
        ).first()
        if allocation is None:
            return {
                "blocked": True,
                "reason": "No open budget allocation exists for this cost centre and year.",
                "steps": [],
            }
        available = allocation.amount
    if not data["eligible"]:
        return {
            "blocked": True,
            "reason": "Resolve the eligible Budget Holder before routing.",
            "steps": [],
        }
    if available is None:
        raise ValidationError(
            {
                "available": "Select a cost centre allocation or provide a scenario budget."
            }
        )
    if amount > available:
        return {
            "blocked": True,
            "reason": "The request exceeds its allocation. Independent exception approval is required.",
            "steps": ["Budget exception", "Budget Holder + Finance", "CFO decision"],
        }
    rules = list(
        ProcurementRule.objects.filter(is_active=True, min_amount__lte=amount).filter(
            Q(max_amount__isnull=True) | Q(max_amount__gt=amount)
        )
    )
    if len(rules) != 1:
        return {
            "blocked": True,
            "reason": "Sourcing policy has a gap or overlap. Resolve the active rules.",
            "steps": [],
        }
    rule = rules[0]
    from django.contrib.auth import get_user_model
    from departments.models import Department
    from requisitions.models import Requisition
    from requisitions.services import apply_emergency_deadline_policy, resolve_workflow_route
    requester = get_user_model().objects.filter(pk=data.get('requester_id')).first() if data.get('requester_id') else data.get('actor')
    department = Department.objects.filter(pk=data.get('department_id')).first() if data.get('department_id') else None
    if requester is None:
        return {'blocked': True, 'reason': 'Choose a valid requester to test the route.', 'steps': []}
    if data.get('department_id') and department is None:
        return {'blocked': True, 'reason': 'Choose a valid department to test the route.', 'steps': []}
    scenario = Requisition(requester=requester, department=department, title='Simulation', request_type=data['requisition_type'], is_emergency=data['emergency'], required_date=data.get('required_date'))
    try:
        apply_emergency_deadline_policy(scenario)
        route = resolve_workflow_route(scenario, scenario_amount=amount)
    except ValidationError as error:
        return {'blocked': True, 'reason': str(error.detail), 'steps': []}
    if route is None or not route.stages.exists():
        return {
            "blocked": True,
            "reason": "No matching active approval route has configured stages.",
            "steps": [],
        }
    if any(
        not stage.approval_level or not stage.approval_level.is_active
        for stage in route.stages.all()
    ):
        return {
            "blocked": True,
            "reason": "Resolve missing or inactive approval authority in this route.",
            "steps": [],
        }
    return {
        "blocked": False,
        "reason": f"{rule.get_procurement_method_display()} · {rule.minimum_quotes} quotation(s). Allocation check excludes unintegrated expenditure; this trace does not approve a purchase.",
        "steps": ["Budget allocation check", rule.get_procurement_method_display()]
        + [stage.name for stage in route.stages.all()]
        + ["Approved purchase order"],
        "policy": rule.name,
        "route": route.name,
    }
