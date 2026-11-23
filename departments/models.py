from django.conf import settings
from django.db import models


class Department(models.Model):
    """An organizational department and its current department head."""

    name = models.CharField(max_length=120, unique=True)
    code = models.CharField(max_length=20, unique=True)
    # Keep the legacy primary name for older clients; campuses is the
    # authoritative multi-school assignment for the organisation workspace.
    campus = models.CharField(max_length=120, blank=True, db_column="school")
    campuses = models.ManyToManyField("School", related_name="departments", blank=True, db_table="departments_department_schools")
    effective_from = models.DateField(null=True, blank=True, db_index=True)
    activation_pending = models.BooleanField(default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=models.SET_NULL, related_name="departments_added")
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


class School(models.Model):
    """A school and the head responsible for it."""

    name = models.CharField(max_length=120, unique=True)
    school_type = models.CharField(max_length=12, blank=True, default='', choices=[
        ('nursery', 'Nursery'), ('primary', 'Primary'), ('secondary', 'Secondary'),
    ])
    code = models.CharField(max_length=20, unique=True)
    region = models.CharField(max_length=40, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_campuses",
        db_column="head_of_school_id",
    )
    address = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=40, blank=True)
    is_active = models.BooleanField(default=True)
    effective_from = models.DateField(null=True, blank=True, db_index=True)
    activation_pending = models.BooleanField(default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=models.SET_NULL, related_name="schools_added")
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
    campus = models.CharField(max_length=120, blank=True, db_column="school")
    effective_from = models.DateField(null=True, blank=True, db_index=True)
    activation_pending = models.BooleanField(default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=models.SET_NULL, related_name="cost_centres_added")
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
    
# Compatibility for older API imports. There is only one model/table: School.
Campus = School


class DepartmentMembership(models.Model):
    school = models.ForeignKey(
        "School", on_delete=models.PROTECT, null=True, blank=True,
        related_name="user_memberships",
    )
    is_primary = models.BooleanField(default=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="department_memberships",
    )

    department = models.ForeignKey(
        Department,
        on_delete=models.PROTECT,
        related_name="memberships",
    )

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["department__name", "user__username"]
        constraints = [
            models.UniqueConstraint(
                fields=["user"], condition=models.Q(is_primary=True, is_active=True),
                name="unique_active_primary_department",
            ),
            models.UniqueConstraint(
                fields=["user", "department"],
                name="unique_user_department_membership",
            )
        ]

    def __str__(self):
        return f"{self.user} — {self.department}"
