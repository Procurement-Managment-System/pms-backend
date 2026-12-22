from django.db import models
from django.conf import settings
from pathlib import Path
from uuid import uuid4
from core.private_storage import private_document_storage


def catalogue_source_storage():
    return private_document_storage()


def catalogue_source_path(instance, filename):
    return f"catalogue_submissions/{uuid4().hex}{Path(filename).suffix.lower()}"


class CatalogueItem(models.Model):
    class ItemType(models.TextChoices):
        GOODS = "goods", "Goods"
        SERVICES = "services", "Services"

    class ProcurementClass(models.TextChoices):
        ACADEMIC = "academic", "Academic"
        NON_ACADEMIC = "non_academic", "Non-academic"
        SHOP_SERVICES = "shop_services", "Shop services"

    name = models.CharField(max_length=200)
    code = models.CharField(max_length=100, blank=True)
    review_status = models.CharField(
        max_length=30,
        choices=[
            (value, value)
            for value in (
                "Approved",
                "Submitted to Finance",
                "Under review",
                "Rejected",
            )
        ],
        default="Approved",
    )
    rejection_reason = models.TextField(blank=True)
    description = models.TextField(blank=True)
    unit = models.CharField(max_length=50, blank=True)
    # The item's price per unit (UGX); requisition lines take it as their estimate.
    unit_price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    school_types = models.JSONField(default=list, blank=True)
    type = models.CharField(
        max_length=20,
        choices=ItemType.choices,
        default=ItemType.GOODS,
    )
    category = models.CharField(max_length=100, blank=True)
    category_record = models.ForeignKey(
        "CatalogueCategory",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="items",
    )
    categories = models.ManyToManyField(
        "CatalogueCategory", blank=True, related_name="catalogue_items"
    )
    procurement_class = models.CharField(max_length=24, choices=ProcurementClass.choices, blank=True)
    classification_depends_on_use = models.BooleanField(default=False)
    reviewer_category = models.ForeignKey(
        "ReviewerCategory", null=True, blank=True, on_delete=models.PROTECT,
        related_name="catalogue_items",
    )
    reviewer_category_label = models.CharField(max_length=100, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class CatalogueCategory(models.Model):
    school_types = models.JSONField(default=list, blank=True)
    name = models.CharField(max_length=100, unique=True)
    code = models.CharField(max_length=50, unique=True)
    type = models.CharField(max_length=20, choices=CatalogueItem.ItemType.choices)
    is_active = models.BooleanField(default=True)
    description = models.TextField(blank=True)
    reviewer_category = models.ForeignKey(
        "ReviewerCategory", null=True, blank=True, on_delete=models.PROTECT,
        related_name="catalogue_categories",
    )

    class Meta:
        ordering = ["name", "pk"]

    def __str__(self):
        return self.name


class ReviewerCategory(models.Model):
    name = models.CharField(max_length=100, unique=True)
    department = models.ForeignKey("departments.Department", on_delete=models.PROTECT)
    # Legacy relationship retained for compatibility. Active reviewers are
    # inherited from Department.reviewer_staff through the System Admin API.
    reviewers = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="catalogue_reviewer_categories",
    )

    class Meta:
        ordering = ["name", "pk"]

    def __str__(self):
        return self.name


class CatalogueAvailability(models.Model):
    """An explicit school/department pair; no rows means shared availability."""

    school = models.ForeignKey('departments.School', on_delete=models.PROTECT)
    department = models.ForeignKey('departments.Department', null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        abstract = True


class ItemAvailability(CatalogueAvailability):
    item = models.ForeignKey(CatalogueItem, on_delete=models.CASCADE, related_name='availability')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['item', 'school', 'department'],
            nulls_distinct=False, name='unique_catalogue_item_availability')]


class CategoryAvailability(CatalogueAvailability):
    category = models.ForeignKey(CatalogueCategory, on_delete=models.CASCADE, related_name='availability')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['category', 'school', 'department'],
            nulls_distinct=False, name='unique_catalogue_category_availability')]


class CatalogueSubmission(models.Model):
    """A complete catalogue proposal, published atomically after Finance review."""

    class SubmissionType(models.TextChoices):
        CATALOGUE_CHANGE = "catalogue_change", "Catalogue change"
        REQUESTER_SUGGESTION = "requester_suggestion", "Requester suggestion"

    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="catalogue_submissions",
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="catalogue_reviews",
    )
    status = models.CharField(
        max_length=16,
        choices=[(s, s) for s in ("Pending", "Approved", "Rejected", "Returned")],
        default="Pending",
    )
    submission_type = models.CharField(
        max_length=32,
        choices=SubmissionType.choices,
        default=SubmissionType.CATALOGUE_CHANGE,
    )
    rows = models.JSONField(default=list)
    revision_of = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='revisions')
    source_name = models.CharField(max_length=255, blank=True)
    source_file = models.FileField(
        upload_to=catalogue_source_path, storage=catalogue_source_storage, blank=True
    )
    review_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
