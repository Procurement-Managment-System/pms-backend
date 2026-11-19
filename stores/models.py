from django.conf import settings
from django.db import models
from django.utils import timezone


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
