from django.conf import settings
from django.db import models


class NotificationEvent(models.TextChoices):
    COMMITTEE_INVITATION = "committee_invitation", "Committee Invitation"
    COMMITTEE_INVITATION_FAILED = "committee_invitation_failed", "Committee Invitation Failed"
    COMMITTEE_RECUSAL = "committee_recusal", "Committee Recusal"
    COMMITTEE_SUBMITTED = "committee_submitted", "Committee Evaluation Submitted"
    COMMITTEE_COMPLETE = "committee_complete", "Committee Complete"
    COMMITTEE_REMINDER = "committee_reminder", "Committee Reminder"
    APPROVAL_REQUEST = "approval_request", "Approval Request"
    APPROVAL_OVERDUE = "approval_overdue", "Approval Overdue"
    FINANCE_ESCALATION = "finance_escalation", "Escalated to CFO"
    RFQ_CLOSING = "rfq_closing", "RFQ Closing"
    BUDGET_EXHAUSTION = "budget_exhaustion", "Budget Exhaustion"
    PO_ISSUED = "po_issued", "PO Issued"
    DELIVERY_EXPECTED = "delivery_expected", "Delivery Expected"
    DELIVERY_DELAYED = "delivery_delayed", "Delivery Delayed"
    DELIVERY_DISCREPANCY = "delivery_discrepancy", "Delivery Discrepancy"
    LOW_STOCK = "low_stock", "Low Stock"
    DELIVERED = "delivered", "Delivered"
    CONTRACT_EXPIRY = "contract_expiry", "Contract Expiry"
    SUPPLIER_PERFORMANCE = "supplier_performance", "Supplier Performance"
    PROCUREMENT_CONFIG_CHANGED = (
        "procurement_config_changed",
        "Procurement Configuration Changed",
    )
    SPECIFICATION_ASSIGNED = "specification_assigned", "Specification Assigned"
    SPECIFICATION_RETURNED = "specification_returned", "Specification Returned"
    GENERAL = "general", "General"
    INVOICE_DECISION = "invoice_decision", "Invoice Decision"
    SUPPLIER_REGISTRATION = "supplier_registration", "Supplier Registration"
    SUPPLIER_INVITATION_REGISTERED = "supplier_invitation_registered", "Invited Supplier Registered"
    SUPPLIER_INVITATION_APPROVED = "supplier_invitation_approved", "Invited Supplier Approved"
    SUPPLIER_APPROVED = "supplier_approved", "Supplier Approved"
    SUPPLIER_REJECTED = "supplier_rejected", "Supplier Rejected"
    PO_ACKNOWLEDGED = "po_acknowledged", "Purchase Order Acknowledged"
    PO_DISPUTED = "po_disputed", "Purchase Order Disputed"
    SUPPLIER_DOCUMENT_REVIEWED = "supplier_document_reviewed", "Supplier Document Reviewed"
    RFQ_ISSUED = "rfq_issued", "RFQ Issued"
    RFQ_CLARIFICATION_QUESTION = "rfq_clarification_question", "RFQ Clarification Question"
    RFQ_CLARIFICATION_ANSWER = "rfq_clarification_answer", "RFQ Clarification Answer"
    SUPPLIER_QUOTE_SUBMITTED = "supplier_quote_submitted", "Supplier Quote Submitted"
    QUOTATION_STATUS_CHANGED = "quotation_status_changed", "Quotation Status Changed"
    AWARD_FINALIZED = "award_finalized", "Award Finalized"
    BOARD_ATTENTION_REQUIRED = (
        "board_attention_required",
        "Board Attention Required",
    )
    BOARD_DECISION_RECORDED = "board_decision_recorded", "Board Decision Recorded"
    AUDIT_ISSUE_ASSIGNED = "audit_issue_assigned", "Audit Issue Assigned"
    AUDIT_ISSUE_REPLIED = "audit_issue_replied", "Audit Issue Replied"
    AUDIT_ISSUE_FOLLOW_UP = "audit_issue_follow_up", "Audit Issue Follow-up"
    AUDIT_ISSUE_CLOSED = "audit_issue_closed", "Audit Issue Closed"
    AUDIT_ISSUE_ESCALATED = "audit_issue_escalated", "Audit Issue Escalated"


class NotificationChannel(models.TextChoices):
    IN_APP = "in_app", "In-App"
    EMAIL = "email", "Email"
    SMS = "sms", "SMS"


class NotificationTemplate(models.Model):
    """Editable message template used to render notifications."""

    name = models.CharField(max_length=150)
    event = models.CharField(max_length=64, choices=NotificationEvent.choices)
    channel = models.CharField(
        max_length=16,
        choices=NotificationChannel.choices,
        default=NotificationChannel.IN_APP,
    )
    subject_template = models.CharField(max_length=255, blank=True)
    body_template = models.TextField(
        help_text="Supports {placeholders} that are filled at send time."
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["event", "name"]

    def __str__(self):
        return f"{self.name} ({self.get_event_display()})"


class NotificationRule(models.Model):
    """Routes an event to a template and a set of recipient roles."""

    name = models.CharField(max_length=150, blank=True)
    event = models.CharField(max_length=64, choices=NotificationEvent.choices)
    template = models.ForeignKey(
        NotificationTemplate,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rules",
    )
    recipient_roles = models.CharField(
        max_length=255,
        blank=True,
        help_text="Comma-separated role names that should receive this event.",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["event", "name"]

    def role_list(self):
        return [role.strip() for role in self.recipient_roles.split(",") if role.strip()]

    def __str__(self):
        return self.name or self.get_event_display()


class Notification(models.Model):
    """An individual notification delivered to a user."""

    class DeliveryStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        DELIVERED = "delivered", "Delivered"
        FAILED = "failed", "Failed"

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    event = models.CharField(
        max_length=64,
        choices=NotificationEvent.choices,
        default=NotificationEvent.GENERAL,
    )
    title = models.CharField(max_length=255)
    message = models.TextField()
    channel = models.CharField(
        max_length=16,
        choices=NotificationChannel.choices,
        default=NotificationChannel.IN_APP,
    )
    related_type = models.CharField(max_length=100, blank=True)
    related_id = models.CharField(max_length=64, blank=True)
    approval_level = models.ForeignKey(
        "approvals.ApprovalLevel", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="notifications",
    )
    submission_at = models.DateTimeField(null=True, blank=True)
    due_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    deduplication_key = models.CharField(max_length=64, null=True, blank=True, unique=True, editable=False)
    delivery_status = models.CharField(max_length=16, choices=DeliveryStatus.choices, default=DeliveryStatus.PENDING)
    delivery_attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["recipient", "is_read"]),
            models.Index(fields=["event"]),
            models.Index(fields=["related_type", "related_id"], name="notification_related_object"),
            models.Index(
                fields=["delivery_status", "last_attempt_at"],
                condition=models.Q(resolved_at__isnull=True), name="notification_pending_delivery",
            ),
        ]

    def __str__(self):
        return f"{self.recipient} - {self.title}"
