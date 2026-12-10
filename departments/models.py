from django.conf import settings
from django.db import models


class Department(models.Model):
    """An organizational department and its current department head."""

    name = models.CharField(max_length=120, unique=True)
    code = models.CharField(max_length=20, unique=True)
    # The current frontend records a campus name on each department.
    campus = models.CharField(max_length=120, blank=True)
    description = models.TextField(blank=True)
    head = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="headed_department",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.code} — {self.name}"


class Campus(models.Model):
    """A campus directory record used by the organisations screen."""

    name = models.CharField(max_length=120, unique=True)
    code = models.CharField(max_length=20, unique=True)
    region = models.CharField(max_length=40, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_campuses",
    )
    address = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=40, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.code} — {self.name}"


class CostCenter(models.Model):
    """A cost centre linked to a department and optionally an accountable owner."""

    name = models.CharField(max_length=120)
    code = models.CharField(max_length=30, unique=True)
    department = models.ForeignKey(
        Department, on_delete=models.PROTECT, related_name="cost_centers"
    )
    campus = models.CharField(max_length=120, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_cost_centers",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.code} — {self.name}"


class ReviewerAssignment(models.Model):
    """Which requisitions a Reviewer may review, by organisation and request type."""

    class RequestType(models.TextChoices):
        ANY = "any", "Any type"
        GOODS = "goods", "Goods"
        SERVICES = "services", "Services"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="reviewer_assignments",
    )
    title = models.CharField(max_length=120)
    # IDs are supplied by the organisation/requisition lookup service. Those
    # directory models are owned by that service and are not duplicated here.
    school = models.PositiveBigIntegerField(null=True, blank=True)
    section = models.PositiveBigIntegerField(null=True, blank=True)
    department = models.ForeignKey(
        Department,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="reviewer_assignments",
    )
    request_type = models.CharField(
        max_length=12,
        choices=RequestType.choices,
        default=RequestType.ANY,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["user_id", "title", "id"]

    def __str__(self):
        return f"{self.title} — {self.user}"
