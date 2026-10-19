from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class Requisition(models.Model):
    class RequestType(models.TextChoices):
        GOODS = "GOODS", "Goods"
        SERVICES = "SERVICES", "Services"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SUBMITTED = "SUBMITTED", "Submitted"

    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requisitions",
    )
    title = models.CharField(max_length=255)
    request_type = models.CharField(max_length=20, choices=RequestType.choices)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.DRAFT
    )
    # Emergency requisitions carry a mandatory justification and are routed to
    # the expedited approval path (the workflow route flagged is_emergency_path).
    is_emergency = models.BooleanField(default=False)
    emergency_justification = models.TextField(blank=True)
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
    submitted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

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
