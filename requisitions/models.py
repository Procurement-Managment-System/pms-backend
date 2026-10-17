from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class Requisition(models.Model):
    class RequestType(models.TextChoices):
        GOODS = "goods", "Goods"
        SERVICES = "services", "Services"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SUBMITTED = "SUBMITTED", "Submitted"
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
    department = models.ForeignKey(
        "departments.Department",
        on_delete=models.PROTECT,
        related_name="requisitions",
    )
    title = models.CharField(max_length=255)
    request_type = models.CharField(max_length=20, choices=RequestType.choices)
    is_emergency = models.BooleanField(default=False)
    emergency_justification = models.TextField(blank=True)
    status = models.CharField(
        max_length=20,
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


class RequisitionItem(models.Model):
    requisition = models.ForeignKey(
        Requisition,
        on_delete=models.CASCADE,
        related_name="items",
    )
    catalogue_item = models.ForeignKey(
        "catalogue.CatalogueItem",
        on_delete=models.PROTECT,
        related_name="requisition_items",
    )
    quantity = models.PositiveIntegerField(default=1)
    notes = models.TextField(blank=True)

    def __str__(self):
        return f"{self.catalogue_item.name} x {self.quantity}"
