from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from .catalogue_workflow_models import (
    OrganisationBudget, OrganisationBudgetPrice, CatalogueApprovalGroup,
    CatalogueReviewTask, CatalogueEscalation, CatalogueWorkflowDecision,
)


class Requisition(models.Model):
    class RequestType(models.TextChoices):
        GOODS = "goods", "Goods"
        SERVICES = "services", "Services"
        MIXED = "mixed", "Goods & services"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SUBMITTED = "SUBMITTED", "Submitted"
        RETURNED_FOR_REVISION = "RETURNED_FOR_REVISION", "Returned for Revision"
        # DH-007: a rejected request does not proceed; it is closed for good.
        REJECTED = "REJECTED", "Rejected"
        APPROVED = "APPROVED", "Approved"
        COMPLETED = "COMPLETED", "Completed"
        RECEIVED = "RECEIVED", "Received"
        DELIVERED = "DELIVERED", "Delivered"
        VERIFIED = "VERIFIED", "Verified"
        DISPUTED = "DISPUTED", "Disputed"

    class PaymentStatus(models.TextChoices):
        UNPAID = "UNPAID", "Unpaid"
        PARTIALLY_PAID = "PARTIALLY_PAID", "Partially paid"
        PAID = "PAID", "Paid"

    shop = models.ForeignKey("departments.Shop", null=True, blank=True, on_delete=models.PROTECT)
    # Academic or non-academic: routes every line of a school request to that
    # approver. Shop requests are always Shop services. Blank on older requests,
    # whose lines carry their own classification.
    classification = models.CharField(max_length=24, blank=True, default="",
        choices=[("academic", "Academic"), ("non_academic", "Non-academic")])
    routing_mode = models.CharField(max_length=16, default="legacy", choices=[("legacy", "Legacy"), ("catalogue", "Catalogue")])
    # The catalogue category the requester chose to browse by. Only a form
    # filter: the request's real categories come from its items.
    selected_category = models.CharField(max_length=150, blank=True, default="")
    catalogue_revision = models.PositiveIntegerField(default=0)
    catalogue_parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="fulfilment_requests")
    fulfilment_group = models.OneToOneField("CatalogueApprovalGroup", null=True, blank=True, on_delete=models.PROTECT, related_name="fulfilment_request")
    section = models.ForeignKey("departments.Section", null=True, blank=True, on_delete=models.PROTECT)
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requisitions",
    )
    # Optional while the requisition is a draft: the department is required
    # at submit time, enforced in the submit action, not at the database level.
    school = models.ForeignKey('departments.School', null=True, blank=True,
        on_delete=models.PROTECT, related_name='requisitions')
    department = models.ForeignKey(
        "departments.Department",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="requisitions",
    )
    title = models.CharField(max_length=255)
    justification = models.TextField(blank=True)
    # Optional while the requisition is a draft: the type is chosen before the
    # request is submitted (DH-003).
    request_type = models.CharField(max_length=20, choices=RequestType.choices, blank=True)
    required_date = models.DateField(null=True, blank=True)
    is_emergency = models.BooleanField(default=False)
    emergency_justification = models.TextField(blank=True)
    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    current_level = models.ForeignKey(
        "approvals.ApprovalLevel",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="requisitions",
    )
    # Emergency requisitions carry a mandatory justification and are routed to
    # the expedited approval path (the workflow route flagged is_emergency_path).
    workflow_route = models.ForeignKey(
        "configuration.WorkflowRoute",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="requisitions",
    )
    # Completed by the delegate (REQ-06) through the technical specification
    # endpoint; read-only everywhere else.
    technical_specifications = models.TextField(blank=True)
    return_reason = models.TextField(blank=True)
    returned_at = models.DateTimeField(null=True, blank=True)
    # Set when an approver rejects the request (DH-007).
    rejection_reason = models.TextField(blank=True)
    rejected_at = models.DateTimeField(null=True, blank=True)
    # Reserved by Finance validation, including while later stages are pending.
    # Cleared when rejected or returned; decisions remain in reviews and audit logs.
    budget_reserved_amount = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True, editable=False,
    )
    # Financial state is independent of approval and delivery workflow state.
    payment_status = models.CharField(
        max_length=16, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID,
        editable=False,
    )
    # Authorization belongs to this submission and its exact contents/route.
    # Prior authorizations remain in the existing audit history on resubmission.
    exception_authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False,
        on_delete=models.PROTECT, related_name="procurement_exceptions_authorized",
    )
    exception_authorized_at = models.DateTimeField(null=True, blank=True, editable=False)
    exception_reason = models.TextField(blank=True, editable=False)
    budget_exception_requested_at = models.DateTimeField(null=True, blank=True, editable=False)
    budget_exception_reason = models.TextField(blank=True, editable=False, db_default="")
    exception_authorized_amount = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True, editable=False,
    )
    exception_fingerprint = models.CharField(max_length=64, blank=True, editable=False)
    submitted_at = models.DateTimeField(null=True, blank=True)
    # AD-010: closed records are soft-archived so their linked approval,
    # delivery, attachment and payment history stays intact and restorable.
    archived_at = models.DateTimeField(null=True, blank=True, editable=False)
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        editable=False,
        on_delete=models.PROTECT,
        related_name="requisitions_archived",
    )
    archive_reason = models.TextField(blank=True, editable=False)
    # A legal hold always wins over a retention rule: a held record cannot be
    # archived until the hold is lifted.
    is_legal_hold = models.BooleanField(default=False)
    legal_hold_reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["archived_at"])]
        constraints = [
            models.CheckConstraint(
                condition=Q(budget_reserved_amount__isnull=True) | Q(budget_reserved_amount__gt=0),
                name="requisition_budget_reservation_positive",
            ),
            models.CheckConstraint(
                condition=Q(payment_status__in=["UNPAID", "PARTIALLY_PAID", "PAID"]),
                name="requisition_payment_status_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(exception_authorized_by__isnull=True, exception_authorized_at__isnull=True,
                      exception_authorized_amount__isnull=True, exception_reason="", exception_fingerprint="")
                    | (Q(exception_authorized_by__isnull=False, exception_authorized_at__isnull=False,
                         exception_authorized_amount__isnull=False, exception_authorized_amount__gt=0)
                       & ~Q(exception_reason="") & ~Q(exception_fingerprint=""))
                ),
                name="requisition_complete_exception_authorization",
            ),
        ]

    def clean(self):
        if self.is_emergency and not self.emergency_justification.strip():
            raise ValidationError(
                {
                    "emergency_justification": (
                        "A justification is required for an emergency request."
                    )
                }
            )

    @property
    def is_archived(self):
        return self.archived_at is not None

    def __str__(self):
        return f"{self.title} ({self.request_type})"


class RequisitionItem(models.Model):
    """One line of a purchase request.

    The line is either a catalogue item or a non-catalogue item. A
    non-catalogue item has no catalogue entry: it carries its own name,
    details and unit instead.
    """

    requisition = models.ForeignKey(
        Requisition,
        on_delete=models.CASCADE,
        related_name="items",
    )
    catalogue_item = models.ForeignKey(
        "catalogue.CatalogueItem",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="requisition_items",
    )
    item_type = models.CharField(
        max_length=20, choices=Requisition.RequestType.choices[:2],
        blank=True,
    )
    purpose = models.TextField(blank=True)
    requested_classification = models.CharField(max_length=24, blank=True, choices=[("academic", "Academic"), ("non_academic", "Non-academic"), ("shop_services", "Shop services")])
    procurement_class = models.CharField(max_length=24, blank=True, editable=False)
    reviewer_category = models.ForeignKey("catalogue.ReviewerCategory", null=True, blank=True, on_delete=models.PROTECT, related_name="request_lines")
    reviewer_department = models.ForeignKey("departments.Department", null=True, blank=True, on_delete=models.PROTECT, related_name="review_lines")
    approval_group = models.ForeignKey("CatalogueApprovalGroup", null=True, blank=True, on_delete=models.PROTECT, related_name="lines")
    review_task = models.ForeignKey("CatalogueReviewTask", null=True, blank=True, on_delete=models.PROTECT, related_name="lines")
    # Used instead of a catalogue item for a non-catalogue request.
    custom_name = models.CharField(max_length=255, blank=True)
    custom_details = models.TextField(blank=True)
    unit = models.CharField(max_length=50, blank=True)
    quantity = models.PositiveIntegerField(default=1)
    # Pricing is recorded during later procurement and approval stages.
    estimated_unit_cost = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    notes = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(catalogue_item__isnull=False) | ~Q(custom_name=""),
                name="requisition_item_has_catalogue_item_or_name",
            ),
        ]

    @property
    def display_name(self):
        """The catalogue item's name, or the name typed for a custom item."""
        if self.catalogue_item_id:
            return self.catalogue_item.name
        return self.custom_name

    def __str__(self):
        return f"{self.display_name} x {self.quantity}"


class SpecificationDelegation(models.Model):
    """Assignment of a requisition's technical specifications to a delegate (REQ-06).

    The requester delegates the request to a knowledgeable user who completes
    ``Requisition.technical_specifications`` and returns the request. While a
    delegation is PENDING the requisition cannot be submitted.
    """

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        RETURNED = "RETURNED", "Returned"

    requisition = models.ForeignKey(
        Requisition,
        on_delete=models.CASCADE,
        related_name="specification_delegations",
    )
    delegated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="specification_delegations_given",
    )
    delegated_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="specification_delegations_received",
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING
    )
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def clean(self):
        if (
            self.delegated_by_id
            and self.delegated_to_id
            and self.delegated_by_id == self.delegated_to_id
        ):
            raise ValidationError(
                {"delegated_to": "A user cannot delegate to themselves."}
            )
        if self.delegated_to_id and not self.delegated_to.is_active:
            raise ValidationError(
                {"delegated_to": "The delegate must be an active user."}
            )

    def __str__(self):
        return f"{self.requisition_id} -> {self.delegated_to}"


class ClarificationTeam(models.TextChoices):
    PROCUREMENT = "procurement", "Procurement Team"
    TECHNICAL = "technical", "Technical Team"
    STORES = "stores", "Stores Team"


class RequisitionMessage(models.Model):
    requisition = models.ForeignKey(Requisition, on_delete=models.CASCADE, related_name="messages")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    author_name = models.CharField(max_length=150)
    body = models.TextField(max_length=2000)
    # Set on a question asked while preparing a request, and kept with the people
    # it was sent to: only they and the requester may read or answer it.
    team = models.CharField(max_length=20, blank=True, choices=ClarificationTeam.choices)
    recipients = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="clarifications_received")
    question = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="replies")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]


class RequisitionReview(models.Model):
    class Decision(models.TextChoices):
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    requisition = models.ForeignKey(
        Requisition, on_delete=models.CASCADE, related_name="reviews"
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="requisition_reviews",
    )
    level = models.ForeignKey(
        "approvals.ApprovalLevel",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    decision = models.CharField(max_length=20, choices=Decision.choices)
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.requisition_id}: {self.decision}"


class FinanceEscalation(models.Model):
    """A Finance reviewer alerted the CFO during one submission round."""

    requisition = models.ForeignKey(
        Requisition, on_delete=models.CASCADE, related_name="finance_escalations",
    )
    approval_level = models.ForeignKey(
        "approvals.ApprovalLevel", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+",
    )
    escalated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+",
    )
    submission_at = models.DateTimeField()
    reason = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("requisition", "submission_at"), name="finance_escalation_per_round",
            ),
        ]


class FinanceBudgetValidation(models.Model):
    """A Finance user's budget check for one submitted requisition round."""

    requisition = models.ForeignKey(
        Requisition,
        on_delete=models.CASCADE,
        related_name="finance_budget_validations",
    )
    submission_at = models.DateTimeField()
    financial_year = models.ForeignKey(
        "configuration.FinancialYear",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="budget_validations",
    )
    validated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="finance_budget_validations",
    )
    requested_amount = models.DecimalField(max_digits=18, decimal_places=2)
    available_amount = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    is_sufficient = models.BooleanField()
    message = models.TextField(blank=True)
    validated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-validated_at", "-pk"]
        indexes = [
            models.Index(
                fields=["requisition", "submission_at"],
                name="fin_budget_valid_round_ix",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(requested_amount__gt=0),
                name="finance_budget_requested_amount_positive",
            ),
        ]

    def __str__(self):
        outcome = "sufficient" if self.is_sufficient else "insufficient"
        return f"Requisition {self.requisition_id}: {outcome} budget validation"


def requisition_attachment_path(instance, filename):
    return f"requisitions/{instance.requisition_id}/{filename}"


def payment_evidence_storage():
    """Receipts are served through the authenticated Finance endpoint only."""
    from core.private_storage import private_document_storage
    return private_document_storage()


def requisition_attachment_storage():
    from core.private_storage import private_document_storage
    return private_document_storage()


class RequisitionAttachment(models.Model):
    """A supporting document on a requisition (DH-002, shown in DH-004)."""

    requisition = models.ForeignKey(
        Requisition, on_delete=models.CASCADE, related_name="attachments"
    )
    file = models.FileField(upload_to=requisition_attachment_path, storage=requisition_attachment_storage)
    original_name = models.CharField(max_length=255)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="requisition_attachments",
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    
    class VerificationStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        VERIFIED = "verified", "Verified"
        REJECTED = "rejected", "Rejected"

    verification_status = models.CharField(
        max_length=20,
        choices=VerificationStatus.choices,
        default=VerificationStatus.PENDING,
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="requisition_attachments_reviewed",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    verification_comment = models.TextField(blank=True)

    class Meta:
        ordering = ["uploaded_at", "id"]

    def __str__(self):
        return f"{self.requisition_id}: {self.original_name}"

def payment_evidence_storage():
    """Receipts are served through the authenticated Finance endpoint only."""
    from core.private_storage import private_document_storage

    return private_document_storage()


def payment_evidence_path(instance, filename):
    return f"payments/{instance.requisition_id}/{uuid4().hex}{Path(filename).suffix.lower()}"


class StaffSignature(models.Model):
    """The account owner's reusable signature, kept outside public media."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="purchase_order_signature")
    image = models.BinaryField()
    updated_at = models.DateTimeField(auto_now=True)


class PurchaseOrder(models.Model):
    """Immutable commercial details, independent of later catalogue/contact edits."""

    class DeliveryStatus(models.TextChoices):
        PENDING = "PENDING", "Pending"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"

    class ReceivingStatus(models.TextChoices):
        NOT_RECEIVED = "NOT_RECEIVED", "Not received"
        PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED", "Partially received"
        RECEIVED = "RECEIVED", "Received"

    receiving_status = models.CharField(
        max_length=18, choices=ReceivingStatus.choices,
        default=ReceivingStatus.NOT_RECEIVED, editable=False,
    )
    requisition = models.OneToOneField(Requisition, on_delete=models.PROTECT, related_name="purchase_order")
    supplier = models.ForeignKey("suppliers.Supplier", on_delete=models.PROTECT, related_name="purchase_orders")
    quote = models.ForeignKey("SupplierQuote", null=True, blank=True, on_delete=models.PROTECT, related_name="purchase_orders")
    supplier_name = models.CharField(max_length=255)
    supplier_email = models.EmailField()
    supplier_address = models.TextField(blank=True)
    requisition_title = models.CharField(max_length=255)
    department_name = models.CharField(max_length=150, blank=True)
    lines = models.JSONField()
    total = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3, default="UGX", editable=False)
    delivery_address = models.TextField()
    expected_delivery_date = models.DateField(null=True, blank=True)
    terms = models.TextField()
    generated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="purchase_orders_generated")
    generated_at = models.DateTimeField(auto_now_add=True)
    delivery_status = models.CharField(max_length=8, choices=DeliveryStatus.choices, default=DeliveryStatus.PENDING)
    delivery_attempts = models.PositiveIntegerField(default=0)
    signing_state = models.CharField(max_length=16, default="UNSIGNED", choices=[("UNSIGNED", "Unsigned"), ("PENDING_CFO", "Awaiting CFO"), ("SIGNED", "Signed")])
    signed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="purchase_orders_signed")
    signed_at = models.DateTimeField(null=True, blank=True)
    signed_document = models.BinaryField(null=True, blank=True, editable=False)
    uploaded_document = models.BinaryField(null=True, blank=True, editable=False)
    distribution_recipient_ids = models.JSONField(default=list, blank=True)
    last_error = models.CharField(max_length=255, blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    dispatched_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="purchase_orders_dispatched")
    award = models.ForeignKey(
        "Award",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="purchase_orders",
    )
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="purchase_orders_acknowledged",
    )
    acknowledgement_note = models.TextField(blank=True)
    disputed_at = models.DateTimeField(null=True, blank=True)
    dispute_reason = models.TextField(blank=True)
    disputed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="purchase_orders_disputed",
    )

    class Meta:
        ordering = ["-generated_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=Q(total__gt=0), name="purchase_order_total_positive"),
            models.CheckConstraint(condition=Q(currency="UGX"), name="purchase_order_currency_ugx"),
            models.CheckConstraint(condition=~Q(delivery_address="") & ~Q(terms=""), name="purchase_order_terms_required"),
            models.CheckConstraint(condition=(
                Q(delivery_status="SENT", dispatched_at__isnull=False, dispatched_by__isnull=False)
                | Q(delivery_status__in=["PENDING", "FAILED"], dispatched_at__isnull=True, dispatched_by__isnull=True)
            ), name="purchase_order_dispatch_complete"),
        ]

    @property
    def reference(self):
        return f"PO-{self.pk:06d}"

    @staticmethod
    def cfo_visible_q():
        """Orders a CFO may see: sent ones, and ones in or past the CFO signing queue."""
        return Q(delivery_status="SENT") | Q(signing_state__in=["PENDING_CFO", "SIGNED"])

    @property
    def visible_to_cfo(self):
        return self.delivery_status == self.DeliveryStatus.SENT or self.signing_state in ("PENDING_CFO", "SIGNED")

    @property
    def status(self):
        if self.disputed_at:
            return "DISPUTED"
        if self.receiving_status != self.ReceivingStatus.NOT_RECEIVED:
            return self.receiving_status
        if self.acknowledged_at:
            return "ACKNOWLEDGED"
        if self.delivery_status == self.DeliveryStatus.SENT:
            return "DISPATCHED"
        return "GENERATED"

    @property
    def latest_delivery_update(self):
        if hasattr(self, "_latest_delivery_updates"):
            update = next(iter(self._latest_delivery_updates), None)
        else:
            update = self.delivery_updates.first()
        if not update:
            return None
        return {
            "status": update.status,
            "expected_date": update.expected_date,
            "actual_date": update.actual_date,
            "carrier_or_reference": update.carrier_or_reference,
            "delay_reason": update.delay_reason,
            "note": update.note,
            "created_at": update.created_at,
        }

    def __str__(self):
        return self.reference


class PurchaseOrderDeliveryUpdate(models.Model):
    class Status(models.TextChoices):
        SCHEDULED = "SCHEDULED", "Scheduled"
        DISPATCHED = "DISPATCHED", "Dispatched"
        IN_TRANSIT = "IN_TRANSIT", "In Transit"
        DELAYED = "DELAYED", "Delayed"
        DELIVERED = "DELIVERED", "Delivered"

    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.PROTECT,
        related_name="delivery_updates",
    )
    status = models.CharField(max_length=16, choices=Status.choices)
    expected_date = models.DateField(null=True, blank=True)
    actual_date = models.DateField(null=True, blank=True)
    carrier_or_reference = models.CharField(max_length=255, blank=True)
    delay_reason = models.TextField(blank=True)
    note = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="purchase_order_delivery_updates",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


class QuotationDocument(models.Model):
    """Supplier-safe requirements prepared before selecting a sourcing route."""

    title = models.CharField(max_length=150)
    content = models.JSONField(default=dict, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="quotation_documents")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    @property
    def reference(self):
        year = self.content.get("issued_on", str(self.created_at.year))[:4]
        kind = self.content.get("kind", "RFQ")
        return f"GH/{kind}/{year}/{self.pk:04d}"

    def __str__(self):
        return self.reference if self.pk else "New RFQ"


class QuotationDocumentItem(models.Model):
    """Reserve each approved line once while its quotation file is in use."""

    document = models.ForeignKey(QuotationDocument, on_delete=models.CASCADE, related_name="item_links")
    item = models.OneToOneField(RequisitionItem, on_delete=models.PROTECT, related_name="quotation_file_line")


class Solicitation(models.Model):
    """An RFQ or RFP issued against an approved requisition."""

    class Kind(models.TextChoices):
        RFQ = "RFQ", "Request for quotation"
        RFP = "RFP", "Request for proposal"
        OPEN_TENDER = "OPEN_TENDER", "Open tender"
        RESTRICTED_TENDER = "RESTRICTED_TENDER", "Restricted tender"
        DIRECT = "DIRECT", "Direct procurement"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PUBLISHED = "PUBLISHED", "Published"

    requisition = models.ForeignKey(Requisition, on_delete=models.PROTECT, related_name="solicitations")
    prepared_quotation = models.OneToOneField(
        QuotationDocument, on_delete=models.PROTECT, null=True, blank=True,
        related_name="sourcing_solicitation",
    )
    class InvitationMode(models.TextChoices):
        INVITED = "INVITED", "Invited suppliers"
        OPEN = "OPEN", "Open to suppliers"
        DIRECT = "DIRECT", "Direct invitation"

    @classmethod
    def public_invitation_kinds(cls):
        return (cls.Kind.OPEN_TENDER, cls.Kind.RFQ, cls.Kind.RFP)

    @classmethod
    def default_invitation_mode(cls, kind):
        return {
            cls.Kind.OPEN_TENDER: cls.InvitationMode.OPEN,
            cls.Kind.DIRECT: cls.InvitationMode.DIRECT,
        }.get(kind, cls.InvitationMode.INVITED)

    kind = models.CharField(max_length=20, choices=Kind.choices)
    invitation_mode = models.CharField(max_length=7, choices=InvitationMode.choices)
    title = models.CharField(max_length=150, blank=True)
    procurement_rule = models.ForeignKey("configuration.ProcurementRule", null=True, blank=True, on_delete=models.PROTECT)
    opening_at = models.DateTimeField(null=True, blank=True)
    requirements = models.JSONField(default=dict, blank=True, editable=False)
    published_pdf = models.BinaryField(null=True, editable=False)
    shared_attachment_ids = models.JSONField(default=list, blank=True)
    instructions = models.TextField()
    closing_at = models.DateTimeField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="solicitations_created")
    created_at = models.DateTimeField(auto_now_add=True)
    published_at = models.DateTimeField(null=True, blank=True, editable=False)
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="solicitations_published")

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=Q(kind__in=["RFQ", "RFP", "OPEN_TENDER", "RESTRICTED_TENDER", "DIRECT"]), name="solicitation_kind_valid"),
            models.CheckConstraint(condition=~Q(instructions=""), name="solicitation_instructions_required"),
            models.CheckConstraint(condition=(
                Q(status="DRAFT", published_at__isnull=True, published_by__isnull=True)
                | Q(status="PUBLISHED", published_at__isnull=False, published_by__isnull=False, closing_at__gt=models.F("published_at"))
            ), name="solicitation_publication_complete"),
        ]

    def save(self, *args, **kwargs):
        if not self.invitation_mode:
            self.invitation_mode = self.default_invitation_mode(self.kind)
        super().save(*args, **kwargs)

    @property
    def effective_status(self):
        from django.utils import timezone

        if (self.status == self.Status.PUBLISHED and self.invitation_mode == self.InvitationMode.DIRECT
                and self.pk):
            responded = getattr(self, "has_responses", None)
            if responded is None:
                responded = self.invitations.filter(quote__isnull=False).exists()
            if responded:
                return "CLOSED"
        if self.status == self.Status.PUBLISHED and self.closing_at <= timezone.now():
            return "CLOSED"
        return self.status

    @property
    def reference(self):
        return f"{self.kind.replace('_', '-')}-{self.pk:06d}"


class SolicitationRequisition(models.Model):
    """Each approved request belongs to at most one competitive sourcing document."""
    solicitation = models.ForeignKey(Solicitation, on_delete=models.CASCADE, related_name="request_links")
    requisition = models.ForeignKey(Requisition, on_delete=models.PROTECT, related_name="sourcing_document_links")
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "pk"]
        constraints = [models.UniqueConstraint(fields=["solicitation", "requisition"], name="unique_sourcing_request")]


class SolicitationInvitation(models.Model):
    class DeliveryStatus(models.TextChoices):
        PENDING = "PENDING", "Pending"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"

    solicitation = models.ForeignKey(Solicitation, on_delete=models.PROTECT, related_name="invitations")
    supplier = models.ForeignKey("suppliers.Supplier", on_delete=models.PROTECT, related_name="solicitation_invitations")
    token = models.UUIDField(default=uuid4, unique=True, editable=False)
    email = models.EmailField()
    delivery_status = models.CharField(max_length=8, choices=DeliveryStatus.choices, default=DeliveryStatus.PENDING)
    delivery_attempts = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=255, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["pk"]
        constraints = [models.UniqueConstraint(fields=["solicitation", "supplier"], name="solicitation_supplier_unique")]


class SolicitationClarification(models.Model):
    solicitation = models.ForeignKey(Solicitation, on_delete=models.CASCADE, related_name="clarifications")
    supplier = models.ForeignKey("suppliers.Supplier", on_delete=models.PROTECT, related_name="rfq_clarifications")
    invitation = models.ForeignKey(SolicitationInvitation, on_delete=models.PROTECT, related_name="clarifications")
    question = models.TextField()
    asked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="rfq_questions")
    asked_at = models.DateTimeField(auto_now_add=True)
    answer = models.TextField(blank=True)
    answered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rfq_answers",
    )
    answered_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    shared_with_all_invitees = models.BooleanField(default=False)

    class Meta:
        ordering = ["asked_at", "pk"]


class SupplierQuote(models.Model):
    class Status(models.TextChoices):
        SUBMITTED = "SUBMITTED", "Submitted"
        UNDER_EVALUATION = "UNDER_EVALUATION", "Under Evaluation"
        AWARDED = "AWARDED", "Awarded"
        NOT_SELECTED = "NOT_SELECTED", "Not Selected"

    invitation = models.OneToOneField(SolicitationInvitation, on_delete=models.PROTECT, related_name="quote")
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    original_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    original_lines = models.JSONField(null=True, blank=True)
    currency = models.CharField(max_length=3, default="UGX", editable=False)
    response = models.TextField()
    submitted_at = models.DateTimeField(auto_now_add=True)
    valid_until = models.DateField(null=True, blank=True)
    delivery_days = models.PositiveIntegerField(null=True, blank=True)
    delivery_date = models.DateField(null=True, blank=True)
    delivery_terms = models.TextField(blank=True)
    payment_terms = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SUBMITTED)
    reference = models.CharField(max_length=32, unique=True, blank=True)

    class Meta:
        ordering = ["submitted_at", "pk"]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="supplier_quote_amount_positive"),
            models.CheckConstraint(condition=Q(currency="UGX"), name="supplier_quote_currency_ugx"),
            models.CheckConstraint(condition=~Q(response=""), name="supplier_quote_response_required"),
        ]


class SupplierQuoteStatusChange(models.Model):
    quote = models.ForeignKey(SupplierQuote, on_delete=models.CASCADE, related_name="status_changes")
    from_status = models.CharField(max_length=20)
    to_status = models.CharField(max_length=20)
    changed_at = models.DateTimeField(auto_now_add=True)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="supplier_quote_status_changes",
    )
    note = models.TextField(blank=True)

    class Meta:
        ordering = ["changed_at", "pk"]


class SupplierQuoteLine(models.Model):
    quote = models.ForeignKey(SupplierQuote, on_delete=models.CASCADE, related_name="lines")
    line_key = models.CharField(max_length=100)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=18, decimal_places=2)
    line_total = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["quote", "line_key"], name="supplier_quote_line_unique"),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="supplier_quote_line_quantity_positive"),
            models.CheckConstraint(condition=Q(unit_price__gt=0), name="supplier_quote_line_price_positive"),
        ]


class SupplierQuoteNegotiation(models.Model):
    """Auditable offer and response history for negotiating a submitted quotation."""

    class Actor(models.TextChoices):
        PROCUREMENT = "PROCUREMENT", "Procurement"
        SUPPLIER = "SUPPLIER", "Supplier"

    class Action(models.TextChoices):
        OFFER = "OFFER", "Offer"
        ACCEPTED = "ACCEPTED", "Accepted"
        DECLINED = "DECLINED", "Declined"

    quote = models.ForeignKey(SupplierQuote, on_delete=models.CASCADE, related_name="negotiations")
    actor = models.CharField(max_length=16, choices=Actor.choices)
    action = models.CharField(max_length=12, choices=Action.choices)
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    lines = models.JSONField(null=True, blank=True)
    message = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="supplier_quote_negotiations")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [
            models.CheckConstraint(condition=Q(amount__isnull=True) | Q(amount__gt=0), name="quote_negotiation_amount_positive"),
            models.CheckConstraint(condition=~Q(message=""), name="quote_negotiation_message_required"),
        ]


def supplier_quote_attachment_storage():
    return FileSystemStorage(location=settings.PRIVATE_MEDIA_ROOT)


def supplier_quote_attachment_path(instance, filename):
    return f"supplier-quotes/{instance.quote_id}/{uuid4().hex}{Path(filename).suffix.lower()}"


class SupplierQuoteAttachment(models.Model):
    quote = models.ForeignKey(SupplierQuote, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to=supplier_quote_attachment_path, storage=supplier_quote_attachment_storage, max_length=255)
    original_name = models.CharField(max_length=255)
    uploaded_at = models.DateTimeField(auto_now_add=True)


class Award(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        FINALIZED = "FINALIZED", "Finalized"

    solicitation = models.ForeignKey(Solicitation, on_delete=models.PROTECT, related_name="awards")
    requisition = models.ForeignKey(Requisition, on_delete=models.PROTECT, related_name="awards")
    winning_quote = models.OneToOneField(SupplierQuote, on_delete=models.PROTECT, related_name="award")
    bid_evaluation = models.ForeignKey(
        "BidEvaluation",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="awards",
    )
    justification = models.TextField()
    awarded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="awards_created",
    )
    awarded_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    finalized_at = models.DateTimeField(null=True, blank=True)
    finalized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="awards_finalized",
    )
    reference = models.CharField(max_length=32, unique=True)

    class BudgetRevision(models.TextChoices):
        NOT_REQUIRED = "NOT_REQUIRED", "Not required"
        PENDING = "PENDING", "Waiting for Finance"
        APPROVED = "APPROVED", "Approved by Finance"
        REJECTED = "REJECTED", "Rejected by Finance"

    # An award above the approved amount waits for Finance to approve the
    # higher amount before it can be finalized (see award_budget.py).
    budget_revision_status = models.CharField(
        max_length=16, choices=BudgetRevision.choices, default=BudgetRevision.NOT_REQUIRED,
    )
    budget_revision_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    budget_revision_note = models.TextField(blank=True)
    budget_revision_decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="award_budget_decisions",
    )
    budget_revision_decided_at = models.DateTimeField(null=True, blank=True)

    class NextDocument(models.TextChoices):
        PURCHASE_ORDER = "PURCHASE_ORDER", "Purchase order"
        CONTRACT = "CONTRACT", "Contract"

    # UAT 22 Dec: one post-award stage. Procurement chooses a purchase order
    # (e.g. books) or a contract (e.g. construction or a service), and that one
    # document covers every line. Blank on older awards: a mixed request then
    # still gets a contract for its services and an order for its goods.
    next_document = models.CharField(max_length=16, choices=NextDocument.choices, blank=True, default="")


class SingleSourcePurchase(models.Model):
    """An immutable sourcing decision following the existing requisition approvals."""

    requisition = models.OneToOneField(
        Requisition, on_delete=models.PROTECT, related_name="single_source_purchase",
    )
    supplier = models.ForeignKey(
        "suppliers.Supplier", on_delete=models.PROTECT, related_name="single_source_purchases",
    )
    justification = models.TextField()
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="single_source_purchases",
    )
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-recorded_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=~Q(justification=""), name="single_source_justification_not_empty"),
        ]


class RequisitionPayment(models.Model):
    """A completed external payment, recorded by Finance rather than executed here."""

    class Method(models.TextChoices):
        BANK_TRANSFER = "bank_transfer", "Bank transfer"
        MOBILE_MONEY = "mobile_money", "Mobile money"
        CHEQUE = "cheque", "Cheque"
        CASH = "cash", "Cash"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        CONFIRMED = "CONFIRMED", "Confirmed"

    requisition = models.ForeignKey(
        Requisition, on_delete=models.PROTECT, related_name="payments",
    )
    supplier_name = models.CharField(max_length=255)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3, default="UGX", editable=False)
    payment_date = models.DateField()
    payment_method = models.CharField(max_length=20, choices=Method.choices)
    transaction_reference = models.CharField(max_length=150)
    evidence = models.FileField(
        upload_to=payment_evidence_path, storage=payment_evidence_storage, max_length=255,
    )
    evidence_original_name = models.CharField(max_length=255, editable=False)
    evidence_sha256 = models.CharField(max_length=64, editable=False)
    notes = models.TextField(blank=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.CONFIRMED, editable=False,
    )
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="payments_confirmed",
    )
    invoice_check = models.JSONField(default=dict, blank=True, editable=False)
    confirmed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-confirmed_at", "-pk"]
        constraints = [
            models.UniqueConstraint(Lower("transaction_reference"), name="payment_transaction_reference_ci_unique"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="payment_amount_positive"),
            models.CheckConstraint(condition=Q(currency="UGX"), name="payment_currency_ugx"),
            models.CheckConstraint(condition=Q(status="CONFIRMED"), name="payment_status_confirmed"),
            models.CheckConstraint(condition=~Q(transaction_reference=""), name="payment_reference_not_empty"),
            models.CheckConstraint(condition=~Q(evidence=""), name="payment_evidence_not_empty"),
            models.CheckConstraint(
                condition=Q(payment_method__in=["bank_transfer", "mobile_money", "cheque", "cash", "other"]),
                name="payment_method_valid",
            ),
        ]

    @property
    def procurement_reference(self):
        return f"REQ-{self.requisition_id:04d}"

    def __str__(self):
        return f"{self.procurement_reference} / {self.transaction_reference}"


class ItemBudgetReservation(models.Model):
    """Immutable priced line snapshot; released holds stay available for audit."""

    requisition = models.ForeignKey(Requisition, on_delete=models.PROTECT, related_name="item_budget_reservations")
    requisition_item = models.ForeignKey(RequisitionItem, null=True, on_delete=models.SET_NULL, related_name="budget_reservations")
    budget_item = models.ForeignKey("configuration.BudgetItem", on_delete=models.PROTECT, related_name="reservations")
    submission_at = models.DateTimeField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    quantity = models.DecimalField(max_digits=16, decimal_places=3)
    released_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["requisition_item", "submission_at"], name="item_budget_submission_unique"),
            models.CheckConstraint(condition=Q(amount__gt=0, quantity__gt=0), name="item_budget_hold_positive"),
        ]


class PaymentItemAllocation(models.Model):
    """Exact payment split across priced request lines, rounded to the cent.

    A request-wide payment is apportioned by approved line value. The split is
    saved once; later catalogue or budget edits never rewrite payment history.
    """

    payment = models.ForeignKey(RequisitionPayment, on_delete=models.PROTECT, related_name="item_allocations")
    requisition_item = models.ForeignKey(RequisitionItem, on_delete=models.PROTECT, related_name="payment_allocations")
    reservation = models.ForeignKey(ItemBudgetReservation, null=True, blank=True, on_delete=models.PROTECT, related_name="payments")
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["payment", "requisition_item"], name="payment_item_allocation_unique"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="payment_item_allocation_positive"),
        ]


class BidEvaluation(models.Model):
    """A procurement officer's evaluation of bids on a requisition.

    Records the evaluation criteria, scores, and the award recommendation
    so that award decisions remain compliant and auditable.
    """

    class Source(models.TextChoices):
        OFFICER = "OFFICER", "Procurement officer"
        COMMITTEE = "COMMITTEE", "Evaluation committee"

    source = models.CharField(max_length=9, choices=Source.choices, default=Source.OFFICER)
    member_count = models.PositiveSmallIntegerField(null=True, blank=True)

    class Recommendation(models.TextChoices):
        AWARD = "award", "Award"
        REJECT = "reject", "Reject"
        REBID = "rebid", "Rebid"
        REVIEW = "review", "Split committee recommendation"

    solicitation = models.ForeignKey(
        Solicitation, null=True, blank=True, on_delete=models.PROTECT, related_name="bid_evaluations",
    )
    requisition = models.ForeignKey(
        Requisition,
        on_delete=models.CASCADE,
        related_name="bid_evaluations",
    )
    evaluated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="bid_evaluations",
    )
    recommended_quote = models.ForeignKey(
        SupplierQuote, null=True, blank=True, on_delete=models.PROTECT, related_name="recommendations",
    )
    evaluation_date = models.DateTimeField(auto_now_add=True)
    criteria = models.TextField(
        help_text="Evaluation criteria used (e.g. price, technical, delivery).",
    )
    score = models.DecimalField(
        max_digits=5, decimal_places=2,
        help_text="Overall weighted score out of 100.",
    )
    recommendation = models.CharField(
        max_length=10,
        choices=Recommendation.choices,
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-evaluation_date", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(score__gte=0) & Q(score__lte=100),
                name="bid_evaluation_score_range",
            ),
        ]

    def __str__(self):
        return f"Bid evaluation {self.pk} for requisition {self.requisition_id}"


class ConflictOfInterestDeclaration(models.Model):
    """A procurement officer's conflict-of-interest declaration for a requisition.

    Ensures award decisions remain compliant by recording whether the evaluator
    has any personal or financial interest in a bidder.
    """

    class Declaration(models.TextChoices):
        NONE = "none", "No conflict"
        DECLARED = "declared", "Conflict declared"
        RECUSED = "recused", "Recused from evaluation"

    requisition = models.ForeignKey(
        Requisition,
        on_delete=models.CASCADE,
        related_name="coi_declarations",
    )
    declared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="coi_declarations",
    )
    declaration_date = models.DateTimeField(auto_now_add=True)
    status = models.CharField(
        max_length=10,
        choices=Declaration.choices,
        default=Declaration.NONE,
    )
    details = models.TextField(
        blank=True,
        help_text="Description of the conflict, if any.",
    )
    recused_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-declaration_date", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["requisition", "declared_by"],
                name="coi_one_declaration_per_requisition_per_user",
            ),
        ]

    def __str__(self):
        return f"COI declaration {self.pk} for requisition {self.requisition_id}"


class ExternalApprovalLink(models.Model):
    """A secure, time-limited approval link for external approvers (PROC-06).

    External approvers can review and approve/reject a requisition without
    logging into the main dashboard by using the unique token URL.
    """

    class Decision(models.TextChoices):
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    requisition = models.ForeignKey(
        Requisition,
        on_delete=models.CASCADE,
        related_name="external_approval_links",
    )
    token = models.UUIDField(default=uuid4, unique=True, editable=False)
    approver_email = models.EmailField()
    approver_name = models.CharField(max_length=255, blank=True)
    expires_at = models.DateTimeField()
    is_used = models.BooleanField(default=False)
    used_at = models.DateTimeField(null=True, blank=True)
    decision = models.CharField(
        max_length=10, choices=Decision.choices, blank=True
    )
    decision_reason = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_external_approval_links",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(expires_at__gt=models.F("created_at")),
                name="external_approval_link_expires_after_created",
            ),
        ]

    def __str__(self):
        return f"External approval link {self.token} for requisition {self.requisition_id}"

    @property
    def is_expired(self):
        from django.utils import timezone
        return timezone.now() > self.expires_at

    @property
    def is_active(self):
        return not self.is_used and not self.is_expired
