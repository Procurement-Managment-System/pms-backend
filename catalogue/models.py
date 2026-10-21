from django.db import models


class CatalogueItem(models.Model):
    class ItemType(models.TextChoices):
        GOODS = "goods", "Goods"
        SERVICES = "services", "Services"

    name = models.CharField(max_length=200)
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
