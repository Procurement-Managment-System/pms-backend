from django.conf import settings
from django.db import models
from django.utils import timezone
from zoneinfo import ZoneInfo
from core.private_storage import private_document_storage


def contract_file_storage():
    return private_document_storage()


class Contract(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PENDING = "PENDING", "Pending approval"
        APPROVED = "APPROVED", "Approved"
        RETURNED = "RETURNED", "Returned for revision"
        REJECTED = "REJECTED", "Rejected"
        TERMINATED = "TERMINATED", "Terminated"
        CLOSED = "CLOSED", "Closed"

    requisition = models.OneToOneField(
        "requisitions.Requisition", on_delete=models.PROTECT, related_name="service_contract",
        null=True, blank=True,
    )
    award = models.ForeignKey(
        "requisitions.Award", on_delete=models.PROTECT, null=True, blank=True,
    )
    winning_quote = models.ForeignKey(
        "requisitions.SupplierQuote", on_delete=models.PROTECT, null=True, blank=True,
    )
    service_lines = models.JSONField(default=list, blank=True)
    title = models.CharField(max_length=200)
    supplier = models.ForeignKey("suppliers.Supplier", on_delete=models.PROTECT)
    department = models.ForeignKey("departments.Department", null=True, blank=True, on_delete=models.PROTECT)
    kind = models.CharField(
        max_length=16,
        choices=[("GOODS", "Goods"), ("SERVICES", "Services"), ("WORKS", "Works")],
    )
    value = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3, default="UGX")
    start_date = models.DateField()
    end_date = models.DateField(db_index=True)
    notice_days = models.PositiveSmallIntegerField(default=30)
    description = models.TextField()
    obligations = models.TextField(blank=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.DRAFT, db_index=True
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        related_name="created_contracts",
    )
    # Chosen by procurement for this contract. They manage it (edit, approve,
    # milestones, evidence, closing) without holding the Contract Officer role.
    contract_officer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assigned_contracts",
    )
    # The supplier confirms, from the supplier portal, that it accepts the approved contract.
    supplier_acknowledged_at = models.DateTimeField(null=True, blank=True)
    supplier_acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="acknowledged_contracts",
    )
    supplier_acknowledgement_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_date__gte=models.F("start_date")),
                name="contract_dates_ordered",
            ),
            models.CheckConstraint(
                condition=models.Q(value__gt=0), name="contract_positive_value"
            ),
        ]

    @property
    def reference(self):
        return f"CT-{self.created_at.year}-{self.pk:05d}"

    @property
    def display_status(self):
        if self.status != self.Status.APPROVED:
            return self.get_status_display()
        today = timezone.localdate(timezone=ZoneInfo("Africa/Kampala"))
        if today > self.end_date:
            return "Expired"
        if today < self.start_date:
            return "Scheduled"
        return (
            "Expiring soon"
            if (self.end_date - today).days <= self.notice_days
            else "Active"
        )

    def __str__(self):
        return self.title


class ContractEvent(models.Model):
    contract = models.ForeignKey(
        Contract, on_delete=models.PROTECT, related_name="events"
    )
    action = models.CharField(max_length=40)
    reason = models.TextField(blank=True)
    changes = models.JSONField(default=dict)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


class ContractMilestone(models.Model):
    contract = models.ForeignKey(
        Contract, on_delete=models.PROTECT, related_name="milestones"
    )
    title = models.CharField(max_length=200)
    due_date = models.DateField()
    obligation = models.TextField(blank=True)
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    completion_notes = models.TextField(blank=True)

    class Meta:
        ordering = ["due_date", "pk"]


class ContractDocument(models.Model):
    contract = models.ForeignKey(
        Contract, on_delete=models.PROTECT, related_name="documents"
    )
    title = models.CharField(max_length=200)
    file = models.FileField(upload_to="contracts/%Y/%m/", storage=contract_file_storage)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True
    )


class ServiceEvidence(models.Model):
    contract = models.ForeignKey(
        Contract, on_delete=models.PROTECT, related_name="evidence"
    )
    milestone = models.ForeignKey(
        ContractMilestone, on_delete=models.PROTECT, null=True, blank=True, related_name="evidence",
    )
    title = models.CharField(max_length=200)
    description = models.TextField()
    delivered_on = models.DateField()
    file = models.FileField(
        upload_to="contracts/evidence/%Y/%m/", storage=contract_file_storage
    )
    status = models.CharField(
        max_length=16,
        choices=[
            ("PENDING", "Pending review"),
            ("APPROVED", "Approved"),
            ("RETURNED", "Returned"),
            ("REJECTED", "Rejected"),
        ],
        default="PENDING",
    )
    reason = models.TextField(blank=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        related_name="contract_evidence",
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        related_name="reviewed_contract_evidence",
    )
    reviewed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)


class ContractChange(models.Model):
    contract = models.ForeignKey(
        Contract, on_delete=models.PROTECT, related_name="change_requests"
    )
    kind = models.CharField(
        max_length=16,
        choices=[
            ("VARIATION", "Variation"),
            ("RENEWAL", "Renewal"),
            ("EXTENSION", "Extension"),
            ("TERMINATION", "Termination"),
        ],
    )
    reason = models.TextField()
    proposed_end_date = models.DateField(null=True, blank=True)
    proposed_value = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    status = models.CharField(
        max_length=16,
        choices=[
            ("PENDING", "Pending review"),
            ("APPROVED", "Approved"),
            ("REJECTED", "Rejected"),
            ("RETURNED", "Returned"),
        ],
        default="PENDING",
    )
    decision_reason = models.TextField(blank=True)
    proposed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        related_name="contract_changes",
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        related_name="reviewed_contract_changes",
    )
    reviewed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


class ContractTemplate(models.Model):
    """GreenHill's Word contract with ``{{placeholders}}`` (see contracts/templates.py)."""

    name = models.CharField(max_length=200)
    file = models.FileField(upload_to="contracts/templates/", storage=contract_file_storage)
    placeholders = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-uploaded_at", "-pk"]

    def __str__(self):
        return self.name
