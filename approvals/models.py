from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class ProcurementMethod(models.TextChoices):
    OPEN_TENDER = "open_tender", "Open Tender"
    RESTRICTED_TENDER = "restricted_tender", "Restricted Tender"
    RFQ = "rfq", "Request for Quotation"
    SINGLE_SOURCE = "single_source", "Single Source"
    DIRECT = "direct", "Direct Procurement"


class ApprovalLevel(models.Model):
    """A named approval level in the procurement workflow."""

    name = models.CharField(max_length=150)
    order = models.PositiveIntegerField(default=0)
    role = models.CharField(
        max_length=100,
        help_text="Role responsible for approving at this level (e.g. Finance).",
    )
    description = models.TextField(blank=True)
    # Largest requisition total this level can give final approval to.
    # Empty means the level never finishes the workflow early.
    approval_limit = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    is_active = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "name"]
        unique_together = ("order", "role")

    def __str__(self):
        return f"{self.order}. {self.name}"


class ApprovalRule(models.Model):
    """Approval matrix row: who approves what, by value band and method."""

    name = models.CharField(max_length=150)
    level = models.ForeignKey(
        ApprovalLevel,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rules",
    )
    procurement_method = models.CharField(
        max_length=32, choices=ProcurementMethod.choices, blank=True
    )
    min_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    max_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    required_approvals = models.PositiveIntegerField(default=1)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["min_amount", "name"]

    def clean(self):
        if self.max_amount is not None and self.max_amount < self.min_amount:
            raise ValidationError(
                {"max_amount": "Maximum amount cannot be less than minimum amount."}
            )

    def __str__(self):
        return self.name


class Delegation(models.Model):
    """Temporary delegation of approval authority from one user to another."""

    delegator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="delegations_given",
    )
    delegate = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="delegations_received",
    )
    scope = models.CharField(
        max_length=150,
        blank=True,
        help_text="Area of authority being delegated (e.g. Procurement approvals).",
    )
    start_date = models.DateField()
    end_date = models.DateField()
    reason = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-start_date"]

    def clean(self):
        if self.delegator_id and self.delegate_id and self.delegator_id == self.delegate_id:
            raise ValidationError({"delegate": "A user cannot delegate to themselves."})
        if self.end_date and self.start_date and self.end_date < self.start_date:
            raise ValidationError(
                {"end_date": "End date cannot be before the start date."}
            )

    def __str__(self):
        return f"{self.delegator} -> {self.delegate}"
