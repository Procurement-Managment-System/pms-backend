from django.conf import settings
from django.db import models


class Requisition(models.Model):
    class RequestType(models.TextChoices):
        GOODS = "goods", "Goods"
        SERVICES = "services", "Services"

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
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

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