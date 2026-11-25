from django.conf import settings
from django.db import models


class ReportType(models.TextChoices):
    CONSUMPTION = "consumption", "Stock consumption"
    SYSTEM_ACTIVITY = "system_activity", "System activity"
    PROCUREMENT_ACTIVITY = "procurement_activity", "Procurement activity"
    PROCUREMENT_RULES = "procurement_rules", "Procurement rules"
    APPROVAL_WORKFLOWS = "approval_workflows", "Approval workflows"
    DEPARTMENTS = "departments", "Departments"
    USER_ACCOUNTS = "user_accounts", "User accounts"
    SYSTEM_CONFIGURATION = "system_configuration", "System configuration"
    # Department reports (DH-010): built for one department, so a Department
    # Head can generate and download them for their own department.
    DEPARTMENT_REQUESTS = "department_requests", "Department requests"
    DEPARTMENT_SPENDING = "department_spending", "Department spending"
    DEPARTMENT_PROCUREMENT = "department_procurement", "Department procurement activity"
    
    EVALUATION_RECOMMENDATION = "evaluation_recommendation", "Evaluation recommendation"
    
    FINANCE_BUDGET_VALIDATIONS = (
        "finance_budget_validations",
        "Finance budget validations",
    )
    FINANCE_PAYMENTS = ("finance_payments", "Finance payments")
    FINANCE_PURCHASE_ORDERS = (
        "finance_purchase_orders",
        "Finance purchase orders",
    )
    FINANCE_DOCUMENT_VERIFICATIONS = (
        "finance_document_verifications",
        "Finance document verifications",
    )
    AUDITOR_SUMMARY = ("auditor_summary", "Audit summary")
    AUDITOR_EXCEPTIONS = ("auditor_exceptions", "Audit exceptions")
    AUDITOR_FINDINGS = ("auditor_findings", "Audit findings")
    AUDITOR_APPROVALS = ("auditor_approvals", "Audit approvals")
    AUDITOR_TRAIL = ("auditor_trail", "Audit trail")


# The reports that belong to a department rather than to the administrators.
DEPARTMENT_REPORT_TYPES = (
    ReportType.DEPARTMENT_REQUESTS,
    ReportType.DEPARTMENT_SPENDING,
    ReportType.DEPARTMENT_PROCUREMENT,
)


FINANCE_REPORT_TYPES = (
    ReportType.FINANCE_BUDGET_VALIDATIONS,
    ReportType.FINANCE_PAYMENTS,
    ReportType.FINANCE_PURCHASE_ORDERS,
    ReportType.FINANCE_DOCUMENT_VERIFICATIONS,
)

AUDITOR_REPORT_TYPES = (
    ReportType.AUDITOR_SUMMARY, ReportType.AUDITOR_EXCEPTIONS,
    ReportType.AUDITOR_FINDINGS, ReportType.AUDITOR_APPROVALS, ReportType.AUDITOR_TRAIL,
)

class ReportRun(models.Model):
    """A generated snapshot that can be retrieved and exported later."""

    class Status(models.TextChoices):
        READY = "ready", "Ready"

    report_type = models.CharField(max_length=40, choices=ReportType.choices)
    title = models.CharField(max_length=160)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.READY)
    filters = models.JSONField(default=dict, blank=True)
    columns = models.JSONField(default=list, blank=True)
    results = models.JSONField(default=list, blank=True)
    summary = models.JSONField(default=dict, blank=True)
    record_count = models.PositiveIntegerField(default=0)
    is_truncated = models.BooleanField(default=False)
    generated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="generated_reports",
    )
    generated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-generated_at", "-id"]

    def __str__(self):
        return f"{self.title} ({self.generated_at:%Y-%m-%d %H:%M})"
