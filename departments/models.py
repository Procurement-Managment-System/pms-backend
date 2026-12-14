from django.conf import settings
from django.db import models
from django.db.models.functions import Coalesce


class Department(models.Model):
    """An organizational department and its current department head."""

    name = models.CharField(max_length=150, unique=True)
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
    reviewer_staff = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="shared_review_departments",
    )
    reviewer_head = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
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

    name = models.CharField(max_length=150, unique=True)
    auth_id = models.BigIntegerField(null=True, blank=True, unique=True)
    physical_campus = models.ForeignKey("PhysicalCampus", null=True, blank=True, on_delete=models.PROTECT, related_name="schools")
    school_type = models.CharField(max_length=16, blank=True, default='', choices=[
        ('nursery', 'Nursery'), ('primary', 'Primary'), ('secondary', 'Secondary'),
        ('international', 'International'),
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
    academic_approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    non_academic_approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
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
    class AssignmentSource(models.TextChoices):
        PMS = "pms", "PMS administrator"
        AUTH = "auth", "GreenHill Auth"

    shop = models.ForeignKey("Shop", null=True, blank=True, on_delete=models.PROTECT)
    physical_campus = models.ForeignKey(
        "PhysicalCampus", null=True, blank=True, on_delete=models.PROTECT,
    )
    section = models.ForeignKey("Section", null=True, blank=True, on_delete=models.PROTECT)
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
        Department, null=True, blank=True,
        on_delete=models.PROTECT,
        related_name="memberships",
    )

    is_active = models.BooleanField(default=True)
    assignment_source = models.CharField(
        max_length=8, choices=AssignmentSource.choices, default=AssignmentSource.PMS,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["department__name", "user__username"]
        constraints = [
            models.UniqueConstraint(
                fields=["user"], condition=models.Q(is_primary=True, is_active=True),
                name="unique_active_primary_department",
            ),
            models.UniqueConstraint(
                models.F("user"), Coalesce("department_id", 0), Coalesce("school_id", 0),
                Coalesce("section_id", 0), Coalesce("physical_campus_id", 0), Coalesce("shop_id", 0),
                name="unique_user_organisation_membership",
            )
        ]

    def __str__(self):
        return f"{self.user} — {self.department}"
class PhysicalCampus(models.Model):
    name = models.CharField(max_length=120, unique=True)
    auth_id = models.BigIntegerField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class AuthDepartmentLink(models.Model):
    """Stable mapping from one Auth department to a shared PMS department."""

    auth_id = models.BigIntegerField(unique=True)
    auth_name = models.CharField(max_length=150)
    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="auth_department_links",
    )
    department = models.ForeignKey(
        Department, on_delete=models.PROTECT, related_name="auth_department_links",
    )
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["auth_name", "auth_id"]

    def __str__(self):
        return f"Auth department {self.auth_id}: {self.auth_name} → {self.department}"


class Shop(models.Model):
    services_approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    reviewers = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="reviewed_shops",
    )
    name = models.CharField(max_length=120, unique=True)
    physical_campus = models.ForeignKey(
        PhysicalCampus, null=True, blank=True, on_delete=models.PROTECT, related_name="shops",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Section(models.Model):
    school = models.ForeignKey("School", on_delete=models.PROTECT, related_name="sections")
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT)
    name = models.CharField(max_length=120)

    class Meta:
        ordering = ["school__name", "name"]

    def __str__(self):
        return f"{self.school.name} / {self.name}"


class ReviewerAssignment(models.Model):
    class AssignmentSource(models.TextChoices):
        PMS = "pms", "PMS administrator"
        AUTH = "auth", "GreenHill Auth"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="reviewer_assignments")
    title = models.CharField(max_length=120)
    school = models.ForeignKey("School", null=True, blank=True, on_delete=models.PROTECT)
    section = models.ForeignKey(Section, null=True, blank=True, on_delete=models.PROTECT)
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.PROTECT)
    assignment_source = models.CharField(
        max_length=8, choices=AssignmentSource.choices, default=AssignmentSource.PMS,
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(school__isnull=False) | models.Q(department__isnull=False),
                name="reviewer_has_organisation_scope",
            ),
        ]
