from django.conf import settings
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone
from django.core.files.storage import FileSystemStorage
from pathlib import Path
from uuid import uuid4


def supplier_document_storage():
    return FileSystemStorage(location=settings.PRIVATE_MEDIA_ROOT)


def supplier_document_path(instance, filename):
    return f"supplier-documents/{instance.supplier_id}/{uuid4().hex}{Path(filename).suffix.lower()}"


class Supplier(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        REJECTED = "REJECTED", "Rejected"
        ACTIVE = "ACTIVE", "Active"
        INACTIVE = "INACTIVE", "Inactive"
        SUSPENDED = "SUSPENDED", "Suspended"

    name = models.CharField(max_length=255)
    registration_number = models.CharField(
        max_length=100, blank=True, null=True, unique=True
    )
    tax_id = models.CharField(max_length=100, blank=True)
    business_type = models.CharField(max_length=100, blank=True)
    website = models.URLField(max_length=255, blank=True)
    country = models.CharField(max_length=100, blank=True)
    city = models.CharField(max_length=100, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    incorporation_date = models.DateField(null=True, blank=True)
    categories = models.ManyToManyField(
        "catalogue.CatalogueCategory",
        blank=True,
        related_name="suppliers",
    )
    contact_person = models.CharField(max_length=255, blank=True)
    email = models.EmailField(max_length=254)
    phone = models.CharField(max_length=32, blank=True)
    address = models.TextField(blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    suspension_reason = models.TextField(blank=True)
    rejection_reason = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="suppliers_updated",
    )

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(Lower("name"), name="suppliers_name_ci_uniq")
        ]

    def __str__(self):
        return self.name


class SageSupplierLink(models.Model):
    company = models.CharField(max_length=64)
    vendor_number = models.CharField(max_length=128)
    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name="sage_links")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["company", "vendor_number"], name="sage_vendor_company_unique"),
            models.UniqueConstraint(fields=["company", "supplier"], name="sage_supplier_company_unique"),
        ]


class SupplierRegistrationInvitation(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        REGISTERED = "REGISTERED", "Registered"
        EXPIRED = "EXPIRED", "Expired"
        REVOKED = "REVOKED", "Revoked"

    email = models.EmailField()
    company_name = models.CharField(max_length=255, blank=True)
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    invited_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    solicitation = models.ForeignKey("requisitions.Solicitation", on_delete=models.PROTECT, null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    expires_at = models.DateTimeField()
    email_sent_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True)
    registered_supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["email"], condition=models.Q(status="PENDING"),
                name="supplier_pending_invitation_email_uniq",
            ),
        ]

    def save(self, *args, **kwargs):
        self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    @property
    def effective_status(self):
        if self.status == self.Status.PENDING and self.expires_at <= timezone.now():
            return self.Status.EXPIRED
        return self.status


class SupplierOnboardingCode(models.Model):
    """A one-time email verification code for supplier self-onboarding."""

    MAX_ATTEMPTS = 5

    email = models.EmailField(db_index=True)
    code_hash = models.CharField(max_length=128)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    is_used = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["email", "is_used"], name="supplier_onboarding_email_idx")
        ]

    def __str__(self):
        return f"Onboarding code for {self.email}"


class SupplierAccount(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="supplier_account",
    )
    supplier = models.ForeignKey(
        Supplier,
        on_delete=models.PROTECT,
        related_name="accounts",
    )
    is_primary = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user} — {self.supplier}"


class SupplierDocument(models.Model):
    class DocumentType(models.TextChoices):
        REGISTRATION_CERTIFICATE = "REGISTRATION_CERTIFICATE", "Registration Certificate"
        TAX_CLEARANCE = "TAX_CLEARANCE", "Tax Clearance"
        TRADING_LICENSE = "TRADING_LICENSE", "Trading License"
        BANK_LETTER = "BANK_LETTER", "Bank Letter"
        OTHER = "OTHER", "Other"

    class Status(models.TextChoices):
        PENDING_REVIEW = "PENDING_REVIEW", "Pending Review"
        VERIFIED = "VERIFIED", "Verified"
        REJECTED = "REJECTED", "Rejected"

    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="documents")
    document_type = models.CharField(max_length=32, choices=DocumentType.choices)
    file = models.FileField(upload_to=supplier_document_path, storage=supplier_document_storage, max_length=255)
    original_name = models.CharField(max_length=255)
    expiry_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING_REVIEW)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="supplier_documents_uploaded",
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="supplier_documents_reviewed",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_comment = models.TextField(blank=True)

    class Meta:
        ordering = ["-uploaded_at", "-pk"]

    @property
    def effective_status(self):
        from configuration.services import organisation_today

        if self.expiry_date and self.expiry_date < organisation_today():
            return "EXPIRED"
        return self.status


class SupplierFollowUp(models.Model):
    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        IN_PROGRESS = "IN_PROGRESS", "In progress"
        RESOLVED = "RESOLVED", "Resolved"

    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, related_name="follow_ups"
    )
    action = models.CharField(max_length=500)
    due_date = models.DateField()
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.OPEN
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="supplier_follow_ups_added",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="supplier_follow_ups_updated",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["due_date", "pk"]

    def __str__(self):
        return f"{self.supplier.name}: {self.action}"
