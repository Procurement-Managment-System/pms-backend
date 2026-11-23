"""Scope the Finance audit trail without changing the shared procurement trail."""

from django.db.models import CharField, Q
from django.db.models.functions import Cast

from approvals.models import ApprovalLevel
from configuration.models import ConfigurationChange, EscalationRule, SystemSetting
from core.permissions import FINANCE_ROLE_PATTERN
from invoices.models import SupplierInvoice
from reports.models import FINANCE_REPORT_TYPES, ReportRun
from requisitions.models import (
    FinanceBudgetValidation,
    Requisition,
    RequisitionAttachment,
    RequisitionPayment,
)

from .models import AuditLog

FINANCE_AUDIT_SETTING = "finance.audit_event_allowlist"
DEFAULT_FINANCE_AUDIT_PAIRS = (
    ("approvals", "other"),
    ("catalogue", "update"),
    ("configuration", "configure"),
    ("configuration", "create"),
    ("configuration", "update"),
    ("finance", "create"),
    ("finance", "update"),
    ("reports", "view"),
    ("requisitions", "approve"),
    ("requisitions", "other"),
    ("requisitions", "reject"),
    ("requisitions", "return"),
    ("requisitions", "update"),
)

REQUISITION_LINKS = (RequisitionAttachment, RequisitionPayment, FinanceBudgetValidation, SupplierInvoice)


def _configured_pairs():
    setting = SystemSetting.objects.filter(key=FINANCE_AUDIT_SETTING).first()
    if not setting or setting.value_type != SystemSetting.ValueType.JSON:
        return DEFAULT_FINANCE_AUDIT_PAIRS

    try:
        value = setting.cast_value()
    except ValueError:
        return DEFAULT_FINANCE_AUDIT_PAIRS

    if not isinstance(value, list) or any(
        not isinstance(pair, list) or len(pair) != 2
        or not isinstance(pair[0], str) or not pair[0] or len(pair[0]) > 100
        or pair[1] not in AuditLog.Action.values
        for pair in value
    ):
        return DEFAULT_FINANCE_AUDIT_PAIRS
    return dict.fromkeys(map(tuple, value))


def _object_ids(queryset):
    return queryset.order_by().annotate(audit_id=Cast("pk", CharField())).values("audit_id")


def _finance_event_scope():
    finance_levels = list(
        ApprovalLevel.objects.filter(role__iregex=FINANCE_ROLE_PATTERN).values_list("pk", flat=True)
    )
    finance_rules = list(
        EscalationRule.objects.filter(escalate_to_role__iregex=FINANCE_ROLE_PATTERN).values_list("pk", flat=True)
    )

    # Generic approval actions are also logged for non-Finance decisions.
    finance_decision = Q(changes__decision_level__to__in=finance_levels)
    escalated = Q(changes__has_key="finance_escalation")
    if finance_levels:
        stage_ids = "|".join(map(str, finance_levels))
        escalated |= Q(details__regex=rf"^Escalation rule [0-9]+ applied to stage ({stage_ids}),")
    if finance_rules:
        rule_ids = "|".join(map(str, finance_rules))
        escalated |= Q(details__regex=rf"^Escalation rule ({rule_ids}) applied to stage ")

    school_proposals = ConfigurationChange.objects.filter(
        tab="Schools & departments", record__kind="School",
    )
    catalogue_proposals = ConfigurationChange.objects.filter(tab="Catalogue & categories")
    requisitions = Q(object_type=Requisition._meta.label)
    budget_submissions = Q(object_type="configuration.BudgetSubmission")
    return {
        ("approvals", "other"): requisitions & escalated,
        ("catalogue", "update"): Q(
            object_type="catalogue.CatalogueSubmission", details__startswith="Finance ",
        ),
        ("configuration", "configure"): Q(
            object_type=ConfigurationChange._meta.label,
            object_id__in=_object_ids(school_proposals | catalogue_proposals),
            details__in=("Configuration proposal approved.", "Configuration proposal rejected."),
        ),
        ("configuration", "create"): budget_submissions,
        ("configuration", "update"): budget_submissions,
        ("reports", "view"): Q(
            object_type=ReportRun._meta.label,
            object_id__in=_object_ids(ReportRun.objects.filter(report_type__in=FINANCE_REPORT_TYPES)),
        ),
        ("requisitions", "approve"): requisitions & finance_decision,
        ("requisitions", "other"): requisitions & (
            Q(changes__has_key="finance_budget_validation")
            | Q(details__startswith="Exception route authorized.")
        ),
        ("requisitions", "reject"): requisitions & (
            finance_decision | Q(details__startswith="Requisition rejected at Finance level ")
        ),
        ("requisitions", "return"): requisitions & Q(
            details__startswith="Requisition returned for revision by Finance.",
        ),
        ("requisitions", "update"): requisitions & (
            Q(details__startswith="Budget Holder referred request for exception review:")
            | Q(details="Procurement financial status updated after payment confirmation.")
        ),
    }


def finance_audit_queryset():
    scope = _finance_event_scope()
    permitted = Q(pk__in=[])
    for module, action in _configured_pairs():
        event = Q(module=module, action=action)
        if module == "finance":
            permitted |= event
        elif (module, action) in scope:
            permitted |= event & scope[module, action]
    return AuditLog.objects.select_related("actor").filter(permitted).order_by("-created_at", "-pk")


def filter_requisition_reference(queryset, requisition_id):
    matches = Q(object_type=Requisition._meta.label, object_id=str(requisition_id))
    for model in REQUISITION_LINKS:
        targets = model.objects.filter(requisition_id=requisition_id)
        matches |= Q(object_type=model._meta.label, object_id__in=_object_ids(targets))
    return queryset.filter(matches)


def related_requisition(entry):
    object_id = entry.object_id
    if not object_id.isdecimal() or not 0 < int(object_id) <= 2**63 - 1:
        return None

    requisition_id = int(object_id)
    if entry.object_type != Requisition._meta.label:
        model = next((link for link in REQUISITION_LINKS if link._meta.label == entry.object_type), None)
        if model is None:
            return None
        requisition_id = model.objects.filter(pk=object_id).values_list("requisition_id", flat=True).first()

    return Requisition.objects.select_related("department").filter(pk=requisition_id).first()
