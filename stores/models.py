from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone
from suppliers.models import supplier_document_storage


class GoodsReceipt(models.Model):
    class DeliveryType(models.TextChoices):
        FULL = "FULL", "Full"
        PARTIAL = "PARTIAL", "Partial"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        VERIFIED = "VERIFIED", "Verified"

    number = models.CharField(max_length=32, unique=True, editable=False)
    purchase_order = models.ForeignKey(
        "requisitions.PurchaseOrder", on_delete=models.PROTECT, related_name="goods_receipts",
    )
    delivery_type = models.CharField(max_length=7, choices=DeliveryType.choices)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.DRAFT)
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="goods_receipts_received",
    )
    received_at = models.DateTimeField(default=timezone.now)
    notes = models.TextField(blank=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="goods_receipts_verified",
        null=True, blank=True,
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-received_at", "-pk"]

    def __str__(self):
        return self.number


class GoodsReceiptLine(models.Model):
    receipt = models.ForeignKey(GoodsReceipt, on_delete=models.CASCADE, related_name="lines")
    po_line_key = models.JSONField()
    catalogue_item = models.ForeignKey(
        "catalogue.CatalogueItem", on_delete=models.PROTECT, null=True, blank=True,
    )
    item_name = models.CharField(max_length=255)
    unit = models.CharField(max_length=50, blank=True)
    ordered_qty = models.PositiveBigIntegerField()
    previously_received_qty = models.PositiveBigIntegerField()
    received_qty = models.PositiveBigIntegerField()
    accepted_qty = models.PositiveBigIntegerField()
    rejected_qty = models.PositiveBigIntegerField()
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["receipt", "po_line_key"], name="stores_receipt_unique_po_line",
            ),
        ]

    @property
    def over_delivery_qty(self):
        outstanding = max(self.ordered_qty - self.previously_received_qty, 0)
        return max(self.received_qty - outstanding, 0)


class DeliveryDiscrepancy(models.Model):
    class Type(models.TextChoices):
        DAMAGED = "DAMAGED", "Damaged"
        WRONG_ITEM = "WRONG_ITEM", "Wrong item"
        OVER_DELIVERED = "OVER_DELIVERED", "Over-delivered"
        UNDER_DELIVERED = "UNDER_DELIVERED", "Under-delivered"
        OTHER = "OTHER", "Other"

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        RESOLVED = "RESOLVED", "Resolved"

    receipt = models.ForeignKey(GoodsReceipt, on_delete=models.CASCADE, related_name="discrepancies")
    line = models.ForeignKey(
        GoodsReceiptLine, on_delete=models.RESTRICT, null=True, blank=True, related_name="discrepancies",
    )
    type = models.CharField(max_length=16, choices=Type.choices)
    quantity = models.PositiveBigIntegerField(default=0)
    description = models.TextField()
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.OPEN)
    resolution_note = models.TextField(blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="resolved_delivery_discrepancies",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    reported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="reported_delivery_discrepancies",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


def discrepancy_photo_path(instance, filename):
    return f"discrepancy-photos/{instance.discrepancy_id}/{uuid4().hex}{Path(filename).suffix.lower()}"


class DiscrepancyPhoto(models.Model):
    discrepancy = models.ForeignKey(DeliveryDiscrepancy, on_delete=models.CASCADE, related_name="photos")
    file = models.FileField(upload_to=discrepancy_photo_path, storage=supplier_document_storage, max_length=255)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=32)
    size = models.PositiveIntegerField()
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]


class VendorScore(models.Model):
    receipt = models.OneToOneField(GoodsReceipt, on_delete=models.PROTECT, related_name="vendor_score")
    supplier = models.ForeignKey("suppliers.Supplier", on_delete=models.PROTECT, related_name="vendor_scores")
    delivery_timeliness = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    quality = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    quantity_accuracy = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    documentation = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    overall = models.DecimalField(max_digits=3, decimal_places=2)
    comment = models.TextField(blank=True)
    scored_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    scored_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    delivery_timeliness__range=(1, 5), quality__range=(1, 5),
                    quantity_accuracy__range=(1, 5), documentation__range=(1, 5),
                    overall__range=(1, 5),
                ),
                name="stores_vendor_score_range",
            ),
        ]



class StockItem(models.Model):
    catalogue_item = models.ForeignKey("catalogue.CatalogueItem", on_delete=models.PROTECT, null=True, blank=True)
    item_name = models.CharField(max_length=255)
    unit = models.CharField(max_length=50, blank=True)
    quantity_on_hand = models.PositiveBigIntegerField(default=0)
    average_unit_cost = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    reorder_level = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["item_name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["catalogue_item"], condition=models.Q(catalogue_item__isnull=False),
                                    name="stores_stock_unique_catalogue_item"),
            models.UniqueConstraint(Lower("item_name"), "unit", condition=models.Q(catalogue_item__isnull=True),
                                    name="stores_stock_unique_custom_item"),
            models.CheckConstraint(condition=models.Q(quantity_on_hand__gte=0), name="stores_stock_nonnegative_balance"),
        ]

    def __str__(self):
        return self.item_name


class StockMovement(models.Model):
    class Type(models.TextChoices):
        RECEIPT = "RECEIPT", "Receipt"
        ISSUE = "ISSUE", "Issue"
        ADJUSTMENT = "ADJUSTMENT", "Adjustment"

    class Direction(models.TextChoices):
        IN = "IN", "In"
        OUT = "OUT", "Out"

    class ReferenceType(models.TextChoices):
        GRN_LINE = "GRN_LINE", "GRN line"
        ISSUE_LINE = "ISSUE_LINE", "Issue line"
        ADJUSTMENT = "ADJUSTMENT", "Adjustment"

    stock_item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="movements")
    movement_type = models.CharField(max_length=10, choices=Type.choices)
    direction = models.CharField(max_length=3, choices=Direction.choices)
    quantity = models.PositiveBigIntegerField()
    unit_cost = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    balance_after = models.PositiveBigIntegerField()
    reference_type = models.CharField(max_length=10, choices=ReferenceType.choices)
    reference_id = models.PositiveBigIntegerField()
    department = models.ForeignKey("departments.Department", on_delete=models.PROTECT, null=True, blank=True)
    cost_center = models.ForeignKey("departments.CostCenter", on_delete=models.PROTECT, null=True, blank=True)
    performed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name="stores_stock_movement_positive_quantity"),
            models.UniqueConstraint(
                fields=["reference_type", "reference_id"], condition=models.Q(movement_type__in=["RECEIPT", "ISSUE"]),
                name="stores_stock_unique_ledger_reference",
            ),
        ]


class StockIssue(models.Model):
    number = models.CharField(max_length=32, unique=True, editable=False)
    department = models.ForeignKey("departments.Department", on_delete=models.PROTECT)
    cost_center = models.ForeignKey("departments.CostCenter", on_delete=models.PROTECT, null=True, blank=True)
    requisition = models.ForeignKey("requisitions.Requisition", on_delete=models.PROTECT, null=True, blank=True)
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    issued_at = models.DateTimeField(default=timezone.now)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_at", "-pk"]

    def __str__(self):
        return self.number


class StockIssueLine(models.Model):
    issue = models.ForeignKey(StockIssue, on_delete=models.PROTECT, related_name="lines")
    stock_item = models.ForeignKey(StockItem, on_delete=models.PROTECT)
    quantity = models.PositiveBigIntegerField()
    unit_cost = models.DecimalField(max_digits=16, decimal_places=2)
    line_value = models.DecimalField(max_digits=36, decimal_places=2)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name="stores_stock_issue_positive_quantity"),
            models.UniqueConstraint(fields=["issue", "stock_item"], name="stores_stock_unique_issue_item"),
        ]


class SageSyncRecord(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        IN_PROGRESS = "IN_PROGRESS", "In progress"
        SYNCED = "SYNCED", "Synced"
        FAILED = "FAILED", "Failed"

    class SyncMethod(models.TextChoices):
        API = "API", "API"
        MANUAL = "MANUAL", "Manual"

    receipt = models.ForeignKey(
        GoodsReceipt, on_delete=models.PROTECT, related_name="sage_sync_records",
    )
    status = models.CharField(max_length=11, choices=Status.choices, default=Status.PENDING, db_index=True)
    sync_method = models.CharField(max_length=6, choices=SyncMethod.choices, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    last_message = models.TextField(blank=True)
    last_error = models.TextField(blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    external_reference = models.CharField(max_length=255, blank=True)
    payload = models.JSONField()
    payload_version = models.PositiveIntegerField(default=1)
    idempotency_key = models.CharField(max_length=32, unique=True)
    synced_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="sage_sync_records",
        null=True, blank=True,
    )
    synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-pk"]
        constraints = [
            models.UniqueConstraint(fields=["receipt"], name="stores_unique_sage_receipt"),
        ]

    def __str__(self):
        return self.idempotency_key
