from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q


class Requisition(models.Model):
    class RequestType(models.TextChoices):
        GOODS = "goods", "Goods"
        SERVICES = "services", "Services"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SUBMITTED = "SUBMITTED", "Submitted"
        RETURNED_FOR_REVISION = "RETURNED_FOR_REVISION", "Returned for Revision"
        # DH-007: a rejected request does not proceed; it is closed for good.
        REJECTED = "REJECTED", "Rejected"
        APPROVED = "APPROVED", "Approved"
        RECEIVED = "RECEIVED", "Received"
        DELIVERED = "DELIVERED", "Delivered"
        VERIFIED = "VERIFIED", "Verified"
        DISPUTED = "DISPUTED", "Disputed"

    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requisitions",
    )
    # Optional while the requisition is a draft: the department is required
    # at submit time, enforced in the submit action, not at the database level.
    department = models.ForeignKey(
        "departments.Department",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="requisitions",
    )
    title = models.CharField(max_length=255)
    # Optional while the requisition is a draft: the type is chosen before the
    # request is submitted (DH-003).
    request_type = models.CharField(max_length=20, choices=RequestType.choices, blank=True)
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
    # Reserved at Budget Holder approval, including while later stages are pending.
    # Cleared when rejected or returned; decisions remain in reviews and audit logs.
    budget_reserved_amount = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True, editable=False,
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(budget_reserved_amount__isnull=True) | Q(budget_reserved_amount__gt=0),
                name="requisition_budget_reservation_positive",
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
    # Used instead of a catalogue item for a non-catalogue request.
    custom_name = models.CharField(max_length=255, blank=True)
    custom_details = models.TextField(blank=True)
    unit = models.CharField(max_length=50, blank=True)
    quantity = models.PositiveIntegerField(default=1)
    # Optional on a draft; DH-002 makes it mandatory when the request is
    # submitted (the catalogue carries no price, so the requester enters it).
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


def requisition_attachment_path(instance, filename):
    return f"requisitions/{instance.requisition_id}/{filename}"


class RequisitionAttachment(models.Model):
    """A supporting document on a requisition (DH-002, shown in DH-004)."""

    requisition = models.ForeignKey(
        Requisition, on_delete=models.CASCADE, related_name="attachments"
    )
    file = models.FileField(upload_to=requisition_attachment_path)
    original_name = models.CharField(max_length=255)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="requisition_attachments",
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["uploaded_at", "id"]

    def __str__(self):
        return f"{self.requisition_id}: {self.original_name}"