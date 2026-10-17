from django.conf import settings
from django.db import models
from django.utils import timezone


class Delivery(models.Model):
    """A delivery recorded against a requisition.

    Procurement records the delivery (which moves the requisition to
    DELIVERED and alerts the requester); the requester then confirms it is
    correct or reports a problem, settling ``verification``.
    """

    class Verification(models.TextChoices):
        PENDING = "pending", "Pending"
        CONFIRMED = "confirmed", "Confirmed"
        DISPUTED = "disputed", "Disputed"

    requisition = models.OneToOneField(
        "requisitions.Requisition",
        on_delete=models.CASCADE,
        related_name="delivery",
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="deliveries_recorded",
    )
    delivered_at = models.DateTimeField(default=timezone.now)
    notes = models.TextField(blank=True)
    verification = models.CharField(
        max_length=16,
        choices=Verification.choices,
        default=Verification.PENDING,
    )
    problem_report = models.TextField(blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="deliveries_verified",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-delivered_at"]

    def __str__(self):
        return f"Delivery of {self.requisition.title}"
