from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models


# Modules a Procurement Officer is authorized to review in the audit trail.
PROCUREMENT_MODULES = {"requisitions", "suppliers", "deliveries", "reports"}


class AuditLogImmutableError(Exception):
    """Audit rows are append-only inside the application."""


IMMUTABLE_MESSAGE = (
    "Audit log entries cannot be changed or deleted through the application. "
    "Old entries may only be removed by a deliberate database maintenance procedure."
)


class AuditLogQuerySet(models.QuerySet):
    """The default queryset refuses bulk changes and deletes.

    Deleting a user still sets ``actor`` to NULL: Django's delete collector
    applies SET_NULL through the plain base manager, not this queryset.
    """

    def update(self, **kwargs):
        raise AuditLogImmutableError(IMMUTABLE_MESSAGE)

    def delete(self):
        raise AuditLogImmutableError(IMMUTABLE_MESSAGE)


class AuditLog(models.Model):
    """Immutable record of an action performed in the system."""

    objects = AuditLogQuerySet.as_manager()

    class Action(models.TextChoices):
        CREATE = "create", "Create"
        UPDATE = "update", "Update"
        DELETE = "delete", "Delete"
        VIEW = "view", "View"
        APPROVE = "approve", "Approve"
        REJECT = "reject", "Reject"
        RETURN = "return", "Return"
        LOGIN = "login", "Login"
        LOGOUT = "logout", "Logout"
        CONFIGURE = "configure", "Configure"
        OTHER = "other", "Other"

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
    )
    actor_name_snapshot = models.CharField(max_length=150, blank=True)
    actor_role = models.CharField(max_length=32, blank=True, db_index=True)
    actor_roles = models.JSONField(default=list, blank=True)
    action = models.CharField(
        max_length=32, choices=Action.choices, default=Action.OTHER
    )
    module = models.CharField(max_length=100)
    object_type = models.CharField(max_length=100, blank=True)
    object_id = models.CharField(max_length=64, blank=True)
    object_repr = models.CharField(max_length=255, blank=True)
    details = models.TextField(blank=True)
    changes = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=32, default="success")
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["module"]),
            models.Index(fields=["object_type", "object_id"]),
            models.Index(fields=["created_at"]),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AuditLogImmutableError(IMMUTABLE_MESSAGE)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AuditLogImmutableError(IMMUTABLE_MESSAGE)

    def __str__(self):
        target = self.object_repr or self.object_type
        return f"[{self.module}] {self.action} {target}".strip()


class AuditFinding(models.Model):
    """An auditor finding, raised and followed up as an issue."""

    class Severity(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"
        CRITICAL = "critical", "Critical"

    class Status(models.TextChoices):
        AWAITING_REPLY = "awaiting_reply", "Awaiting reply"
        TO_REVIEW = "to_review", "To review"
        CLOSED = "closed", "Closed"

    class RecordType(models.TextChoices):
        REQUISITION = "requisition", "Request"
        RFQ = "rfq", "RFQ"
        QUOTE = "quote", "Quote"
        PURCHASE_ORDER = "purchase_order", "Purchase order"
        GOODS_RECEIPT = "goods_receipt", "Goods receipt"
        INVOICE = "invoice", "Invoice"
        PAYMENT = "payment", "Payment"
        AUDIT_EVENT = "audit_event", "Audit event"

    title = models.CharField(max_length=200)
    area = models.CharField(max_length=100, blank=True, default="other")
    description = models.TextField()
    recommendation = models.TextField(blank=True)
    severity = models.CharField(max_length=16, choices=Severity.choices, default=Severity.MEDIUM)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.AWAITING_REPLY)
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_findings")
    due_date = models.DateField(null=True, blank=True)
    record_type = models.CharField(max_length=32, choices=RecordType.choices, blank=True)
    record_id = models.CharField(max_length=64, blank=True)
    record_reference = models.CharField(max_length=40, blank=True)
    audit_log = models.ForeignKey(
        AuditLog, null=True, blank=True, on_delete=models.PROTECT, related_name="issues",
    )
    escalated_at = models.DateTimeField(null=True, blank=True)
    follow_up_count = models.PositiveIntegerField(default=0)
    replied_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name="audit_issues_closed",
    )
    linked_records = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="audit_findings_created")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    evidence = GenericRelation("AuditEvidence", related_query_name="finding")

    class Meta:
        ordering = ["-created_at", "-pk"]

    @property
    def reference(self):
        return f"ISS-{self.pk:04d}"

    def __str__(self):
        return self.title


class AuditIssueReply(models.Model):
    class Kind(models.TextChoices):
        OWNER_REPLY = "owner_reply", "Owner reply"
        FOLLOW_UP_REQUEST = "follow_up_request", "Follow-up request"
        CLOSING_NOTE = "closing_note", "Closing note"

    issue = models.ForeignKey(
        AuditFinding, on_delete=models.CASCADE, related_name="replies",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="audit_issue_replies",
    )
    kind = models.CharField(max_length=24, choices=Kind.choices)
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    evidence = GenericRelation("AuditEvidence", related_query_name="reply")

    class Meta:
        ordering = ["created_at", "pk"]

    def __str__(self):
        return f"{self.issue_id}: {self.kind}"


class AuditException(models.Model):
    class Severity(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"
        CRITICAL = "critical", "Critical"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        UNDER_REVIEW = "under_review", "Under review"
        RESOLVED = "resolved", "Resolved"
        CLOSED = "closed", "Closed"

    record_type = models.CharField(max_length=40)
    record_id = models.CharField(max_length=64)
    exception_type = models.CharField(max_length=100)
    severity = models.CharField(max_length=16, choices=Severity.choices, default=Severity.MEDIUM)
    description = models.TextField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    finding = models.ForeignKey(AuditFinding, null=True, blank=True, on_delete=models.SET_NULL, related_name="exceptions")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="audit_exceptions_created")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    evidence = GenericRelation("AuditEvidence", related_query_name="exception")

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"{self.exception_type}: {self.record_type}/{self.record_id}"


class AuditEvidence(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveBigIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    file = models.FileField(upload_to="audit/evidence/%Y/%m/")
    original_name = models.CharField(max_length=255)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="audit_evidence_uploaded")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-uploaded_at", "-pk"]
