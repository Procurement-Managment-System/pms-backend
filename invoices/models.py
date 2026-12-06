from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q

from requisitions.models import payment_evidence_storage


DUPLICATE_INVOICE_MESSAGE = "This supplier already has an invoice with this number."


def invoice_document_path(instance, filename):
    parent = instance.purchase_order_id or f"contract-{instance.contract_id}"
    return f"invoices/{parent}/{uuid4().hex}{Path(filename).suffix.lower()}"


class SupplierInvoice(models.Model):
    class Status(models.TextChoices):
        RECORDED = "RECORDED", "Recorded"
        VERIFIED = "VERIFIED", "Verified"
        REJECTED = "REJECTED", "Rejected"
        ON_HOLD = "ON_HOLD", "On hold"

    class MatchStatus(models.TextChoices):
        NOT_CHECKED = "NOT_CHECKED", "Not checked"
        MATCHED = "MATCHED", "Matched"
        MISMATCH = "MISMATCH", "Mismatch"

    number = models.CharField(max_length=32, unique=True, editable=False)
    invoice_number = models.CharField(max_length=150)
    purchase_order = models.ForeignKey(
        "requisitions.PurchaseOrder", on_delete=models.PROTECT, related_name="invoices", null=True, blank=True,
    )
    contract = models.ForeignKey(
        "contracts.Contract", on_delete=models.PROTECT, related_name="invoices", null=True, blank=True,
    )
    requisition = models.ForeignKey(
        "requisitions.Requisition", on_delete=models.PROTECT, related_name="invoices", editable=False,
    )
    supplier = models.ForeignKey(
        "suppliers.Supplier", on_delete=models.PROTECT, related_name="invoices", editable=False,
    )
    invoice_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    currency = models.CharField(max_length=3)
    amount = models.DecimalField(max_digits=16, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    tax_amount = models.DecimalField(
        max_digits=16, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(Decimal("0"))],
    )
    document = models.FileField(upload_to=invoice_document_path, storage=payment_evidence_storage, max_length=255)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.RECORDED)
    match_status = models.CharField(max_length=11, choices=MatchStatus.choices, default=MatchStatus.NOT_CHECKED)
    match_details = models.JSONField(default=dict, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="invoices_decided",
        null=True, blank=True,
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.TextField(blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="invoices_recorded",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(purchase_order__isnull=False, contract__isnull=True)
                | Q(purchase_order__isnull=True, contract__isnull=False),
                name="invoice_exactly_one_source",
            ),
            models.UniqueConstraint(
                fields=["supplier", "invoice_number"], condition=~Q(status="REJECTED"),
                name="invoice_unique_active_supplier_number",
                violation_error_message=DUPLICATE_INVOICE_MESSAGE,
            ),
            models.CheckConstraint(condition=Q(amount__gt=0), name="invoice_amount_positive"),
            models.CheckConstraint(condition=Q(tax_amount__gte=0) | Q(tax_amount__isnull=True), name="invoice_tax_nonnegative"),
            models.CheckConstraint(condition=Q(due_date__gte=F("invoice_date")) | Q(due_date__isnull=True), name="invoice_due_after_issue"),
            models.CheckConstraint(condition=~Q(invoice_number=""), name="invoice_supplier_number_required"),
            models.CheckConstraint(condition=~Q(document=""), name="invoice_document_required"),
        ]

    def clean(self):
        from configuration.services import organisation_today

        errors = {}
        if self.invoice_date and self.invoice_date > organisation_today():
            errors["invoice_date"] = "An invoice cannot be dated in the future."
        if self.invoice_date and self.due_date and self.due_date < self.invoice_date:
            errors["due_date"] = "The due date must be on or after the invoice date."
        if self.purchase_order_id:
            order = self.purchase_order
            if self.currency and self.currency != order.currency:
                errors["currency"] = "Use the purchase order currency."
            if self.supplier_id and self.supplier_id != order.supplier_id:
                errors["supplier"] = "Use the purchase order supplier."
            if self.requisition_id and self.requisition_id != order.requisition_id:
                errors["requisition"] = "Use the purchase order requisition."
        if self.contract_id:
            contract = self.contract
            if self.currency and self.currency != contract.currency:
                errors["currency"] = "Use the contract currency."
            if self.supplier_id and self.supplier_id != contract.supplier_id:
                errors["supplier"] = "Use the contract supplier."
            if self.requisition_id and self.requisition_id != contract.requisition_id:
                errors["requisition"] = "Use the contract requisition."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.number
