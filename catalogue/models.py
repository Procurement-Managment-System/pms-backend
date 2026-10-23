from django.db import models


class CatalogueItem(models.Model):
    class ItemType(models.TextChoices):
        GOODS = "goods", "Goods"
        SERVICES = "services", "Services"

    name = models.CharField(max_length=200)
    code = models.CharField(max_length=100, blank=True)
    review_status = models.CharField(
        max_length=30,
        choices=[(value, value) for value in (
            "Approved", "Submitted to Finance", "Under review", "Rejected",
        )],
        default="Approved",
    )
    rejection_reason = models.TextField(blank=True)
    description = models.TextField(blank=True)
    type = models.CharField(
        max_length=20,
        choices=ItemType.choices,
        default=ItemType.GOODS,
    )
    category = models.CharField(max_length=100, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class CatalogueCategory(models.Model):
    name = models.CharField(max_length=100, unique=True)
    code = models.CharField(max_length=50, unique=True)
    type = models.CharField(max_length=20, choices=CatalogueItem.ItemType.choices)
    is_active = models.BooleanField(default=True)
    description = models.TextField(blank=True)

    class Meta:
        ordering = ["name", "pk"]

    def __str__(self):
        return self.name
