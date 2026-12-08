from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.core.files.storage import FileSystemStorage
from uuid import uuid4

from approvals.models import ApprovalLevel, ProcurementMethod


class SystemSetting(models.Model):
    """A single configurable procurement/system parameter."""

    class ValueType(models.TextChoices):
        STRING = "string", "String"
        INTEGER = "integer", "Integer"
        DECIMAL = "decimal", "Decimal"
        BOOLEAN = "boolean", "Boolean"
        JSON = "json", "JSON"

    class Group(models.TextChoices):
        GENERAL = "general", "General"
        PROCUREMENT = "procurement", "Procurement"
        APPROVALS = "approvals", "Approvals"
        NOTIFICATIONS = "notifications", "Notifications"
        FINANCE = "finance", "Finance"
        SECURITY = "security", "Security"

    key = models.CharField(max_length=150, unique=True)
    label = models.CharField(max_length=200)
    value = models.TextField(blank=True)
    value_type = models.CharField(
        max_length=16, choices=ValueType.choices, default=ValueType.STRING
    )
    group = models.CharField(
        max_length=32, choices=Group.choices, default=Group.GENERAL
    )
    description = models.TextField(blank=True)
    is_editable = models.BooleanField(default=True)
    is_secret = models.BooleanField(default=False)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="settings_updated",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["group", "key"]
        verbose_name = "System Setting"
        verbose_name_plural = "System Settings"

    def cast_value(self):
        if self.value_type == self.ValueType.INTEGER:
            return int(self.value)
        if self.value_type == self.ValueType.DECIMAL:
            from decimal import Decimal

            return Decimal(self.value)
        if self.value_type == self.ValueType.BOOLEAN:
            return self.value.strip().lower() in {"1", "true", "yes", "on"}
        if self.value_type == self.ValueType.JSON:
            import json

            return json.loads(self.value or "null")
        return self.value

    def clean(self):
        from .budget_alert_settings import HIGH_USAGE_PERCENT, REPEAT_DAYS, parse_budget_alert_value

        super().clean()
        if self.key in {HIGH_USAGE_PERCENT, REPEAT_DAYS}:
            try:
                parse_budget_alert_value(self.key, self.value, self.value_type)
            except InvalidOperation as error:
                raise ValidationError({"value": "Enter a decimal percentage from 0 to 100."}) from error
            except ValueError as error:
                raise ValidationError({"value": str(error)}) from error

    def __str__(self):
        return self.key


class ProcurementRule(models.Model):
    """A procurement rule mapping a value band to a procurement method."""

    name = models.CharField(max_length=150)
    code = models.CharField(max_length=50, unique=True)
    description = models.TextField(blank=True)
    procurement_method = models.CharField(
        max_length=32, choices=ProcurementMethod.choices
    )
    min_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    max_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    requires_rfq = models.BooleanField(default=False)
    minimum_quotes = models.PositiveSmallIntegerField(default=1)
    minimum_evaluation_committee_members = models.PositiveSmallIntegerField(default=3)
    requires_board_approval = models.BooleanField(default=False)
    currency = models.CharField(max_length=8, default="UGX")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["min_amount", "name"]

    def clean(self):
        if self.max_amount is not None and self.max_amount < self.min_amount:
            raise ValidationError(
                {"max_amount": "Maximum amount cannot be less than minimum amount."}
            )

    def __str__(self):
        return f"{self.name} ({self.get_procurement_method_display()})"


class FinancialPeriod(models.Model):
    """A financial year or a budget period within a year."""

    class Kind(models.TextChoices):
        FINANCIAL_YEAR = "financial_year", "Financial year"
        BUDGET_PERIOD = "budget_period", "Budget period"

    name = models.CharField(max_length=150)
    code = models.CharField(max_length=50, unique=True)
    kind = models.CharField(
        max_length=20, choices=Kind.choices, default=Kind.FINANCIAL_YEAR
    )
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="terms",
    )
    start_date = models.DateField()
    end_date = models.DateField()
    is_closed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_date", "code"]

    @property
    def status(self):
        from .services import organisation_today

        today = organisation_today()
        if self.is_closed or self.end_date < today:
            return "closed"
        if self.start_date > today:
            return "upcoming"
        return "active"

    def clean(self):
        if self.start_date >= self.end_date:
            raise ValidationError({"start_date": "Start date must be before end date."})

        if self.kind == self.Kind.BUDGET_PERIOD:
            if not self.parent_id:
                raise ValidationError({"parent": "Budget periods require a parent financial year."})
            if self.parent.kind != self.Kind.FINANCIAL_YEAR:
                raise ValidationError({"parent": "Parent must be a financial year."})
            if self.start_date < self.parent.start_date or self.end_date > self.parent.end_date:
                raise ValidationError({"__all__": "Budget period must fall within its parent financial year."})

            for existing in FinancialPeriod.objects.filter(
                kind=self.Kind.BUDGET_PERIOD,
                parent_id=self.parent_id,
            ).exclude(pk=self.pk):
                if self.overlaps(existing):
                    raise ValidationError({"__all__": "Budget periods under the same year cannot overlap."})
        else:
            if self.parent_id is not None:
                raise ValidationError({"parent": "Financial years cannot have a parent."})

            for existing in FinancialPeriod.objects.filter(
                kind=self.Kind.FINANCIAL_YEAR,
            ).exclude(pk=self.pk):
                if self.overlaps(existing):
                    raise ValidationError({"__all__": "Financial years cannot overlap."})

        if self.kind == self.Kind.FINANCIAL_YEAR and self.pk:
            for term in self.terms.exclude(pk=self.pk):
                if term.start_date < self.start_date or term.end_date > self.end_date:
                    raise ValidationError({"end_date": "Parent financial year dates cannot exclude existing terms."})

    def overlaps(self, other):
        return self.start_date < other.end_date and other.start_date < self.end_date

    def __str__(self):
        return self.name


class WorkflowRoute(models.Model):
    """A named procurement workflow route (branch) for requisitions."""

    class RequisitionType(models.TextChoices):
        GOODS = "goods", "Goods"
        SERVICES = "services", "Services"
        ANY = "any", "Any"

    name = models.CharField(max_length=150)
    code = models.CharField(max_length=50, unique=True)
    requisition_type = models.CharField(
        max_length=16, choices=RequisitionType.choices, default=RequisitionType.ANY
    )
    description = models.TextField(blank=True)
    is_emergency_path = models.BooleanField(default=False)
    is_exception_path = models.BooleanField(default=False)
    selection_priority = models.PositiveIntegerField(default=1000)
    requester_role = models.CharField(max_length=100, blank=True)
    requester_department = models.ForeignKey('departments.Department', null=True, blank=True, on_delete=models.PROTECT, related_name='requester_workflow_routes')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=~Q(is_emergency_path=True, is_exception_path=True),
                name="workflow_route_distinct_exception_path",
            ),
        ]

    def __str__(self):
        return self.name


class WorkflowRouteStage(models.Model):
    """An ordered approval stage belonging to a workflow route.

    Adjacent required Finance and Budget Holder stages marked is_parallel
    form one approval step. Both decisions are required before advancing.
    """

    route = models.ForeignKey(
        WorkflowRoute, on_delete=models.CASCADE, related_name="stages"
    )
    name = models.CharField(max_length=150)
    order = models.PositiveIntegerField(default=0)
    approval_level = models.ForeignKey(
        ApprovalLevel,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="route_stages",
    )
    is_parallel = models.BooleanField(default=False)
    is_required = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["route", "order"]
        unique_together = ("route", "order")

    def __str__(self):
        return f"{self.route.name} - {self.order}. {self.name}"


class EscalationRule(models.Model):
    """Escalates a stalled approval stage after a set number of hours."""

    scope = models.CharField(max_length=150, blank=True)
    transfer_approval = models.BooleanField(default=True)
    name = models.CharField(max_length=150)
    route = models.ForeignKey(
        WorkflowRoute,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="escalation_rules",
    )
    approval_level = models.ForeignKey(
        ApprovalLevel,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="escalation_rules",
    )
    escalate_after_hours = models.PositiveIntegerField(default=48)
    escalate_to_role = models.CharField(max_length=100, blank=True)
    notify_delegator = models.BooleanField(default=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["escalate_after_hours", "name"]

    def __str__(self):
        return self.name


class FinancialYear(models.Model):
    name = models.CharField(max_length=80, unique=True)
    start_date = models.DateField()
    end_date = models.DateField()
    is_closed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-start_date"]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__gte=F("start_date")),
                name="financial_year_valid_dates",
            ),
        ]

    def __str__(self):
        return self.name


class BudgetAllocation(models.Model):
    """Approved allocation for one existing cost centre and financial year."""

    cost_center = models.ForeignKey(
        "departments.CostCenter",
        on_delete=models.PROTECT,
        related_name="budget_allocations",
    )
    financial_year = models.ForeignKey(
        FinancialYear, on_delete=models.PROTECT, related_name="allocations"
    )
    amount = models.DecimalField(max_digits=16, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["cost_center__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["cost_center", "financial_year"],
                name="unique_cost_center_year_allocation",
            ),
            models.CheckConstraint(
                condition=Q(amount__gte=0), name="budget_allocation_nonnegative"
            ),
        ]

    def __str__(self):
        return f"{self.cost_center.code} / {self.financial_year.name}"


class BudgetLine(models.Model):
    allocation = models.ForeignKey(
        BudgetAllocation, on_delete=models.PROTECT, related_name="lines"
    )
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=50)
    gl_code = models.CharField(max_length=50, blank=True)
    amount = models.DecimalField(max_digits=16, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["allocation", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["allocation", "code"], name="unique_allocation_budget_line_code"
            ),
            models.CheckConstraint(
                condition=Q(amount__gte=0), name="budget_line_nonnegative"
            ),
        ]

    def __str__(self):
        return f"{self.code} / {self.name}"


class BudgetItem(models.Model):
    """An item limit within a cost-centre line; legacy aggregate lines remain valid."""

    section = models.ForeignKey("departments.Section", on_delete=models.PROTECT, null=True, blank=True)
    shared_department = models.BooleanField(default=False)
    line = models.ForeignKey(BudgetLine, on_delete=models.PROTECT, related_name="items")
    school = models.ForeignKey("departments.School", on_delete=models.PROTECT, related_name="budget_items")
    catalogue_item = models.ForeignKey("catalogue.CatalogueItem", on_delete=models.PROTECT, related_name="budget_items")
    category = models.ForeignKey("catalogue.CatalogueCategory", on_delete=models.PROTECT, related_name="budget_items")
    start_date = models.DateField()
    end_date = models.DateField()
    unit = models.CharField(max_length=50)
    unit_cost = models.DecimalField(max_digits=16, decimal_places=2)
    maximum_quantity = models.DecimalField(max_digits=16, decimal_places=3)
    amount = models.DecimalField(max_digits=16, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["line_id", "catalogue_item_id", "start_date"]
        indexes = [models.Index(fields=["school", "catalogue_item", "start_date", "end_date"], name="budget_item_scope_dates")]
        constraints = [
            models.CheckConstraint(condition=Q(end_date__gte=F("start_date")), name="budget_item_valid_dates"),
            models.CheckConstraint(condition=Q(unit_cost__gt=0, maximum_quantity__gt=0, amount__gt=0), name="budget_item_positive_limits"),
            models.UniqueConstraint(fields=["line", "school", "catalogue_item", "start_date", "end_date"], name="budget_item_unique_period"),
        ]

    def clean(self):
        from core.procurement_policy import is_payroll

        if not self.catalogue_item_id or not self.school_id or not self.category_id:
            return
        year = self.line.allocation.financial_year
        if year.is_closed:
            raise ValidationError("This financial year is closed.")
        if self.start_date > self.end_date:
            raise ValidationError("End date must follow the start date.")
        if self.start_date < year.start_date or self.end_date > year.end_date:
            raise ValidationError("Choose dates within the financial year.")
        center = self.line.allocation.cost_center
        cache = getattr(self, "_budget_validation_cache", None)
        schools = cache["campuses"].get(center.department_id, set()) if cache is not None else set(center.department.campuses.values_list("pk", flat=True))
        matches = center.campus == self.school.name if center.campus else self.school_id in schools or center.department.campus == self.school.name
        if not matches:
            raise ValidationError("Choose a school belonging to this cost centre.")
        if self.section_id and self.section.school_id != self.school_id:
            raise ValidationError("Choose a section in the budget school.")
        if self.shared_department and (center.campus or self.section_id):
            raise ValidationError("A shared department item requires a shared cost centre and no section.")
        from catalogue.availability import items_for, categories_for
        from catalogue.models import CatalogueItem
        pairs = [(self.school_id, center.department_id)]
        if cache is None:
            available = items_for(CatalogueItem.objects.filter(is_active=True, review_status="Approved"), pairs)
            item_available = available.filter(pk=self.catalogue_item_id).exists()
            category_available = categories_for(pairs).filter(pk=self.category_id).exists()
            category_contains = self.catalogue_item.categories.filter(pk=self.category_id).exists()
        else:
            item_available, category_available = cache["availability"][(self.school_id, center.department_id)]
            item_available = self.catalogue_item_id in item_available
            category_available = self.category_id in category_available
            category_contains = (self.catalogue_item_id, self.category_id) in cache["item_categories"]
        if not self.school.is_active or not item_available or not category_available:
            raise ValidationError("This item is unavailable for this school and department.")
        if not category_contains and self.catalogue_item.category_record_id != self.category_id:
            raise ValidationError("Choose a category containing this item.")
        if is_payroll(self.catalogue_item.name, self.category.name, self.line.name):
            raise ValidationError("Salaries and allowances are excluded.")
        if self.amount != (self.unit_cost * self.maximum_quantity).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):
            raise ValidationError("Amount must equal unit cost × maximum quantity.")
        if cache is None:
            overlaps = BudgetItem.objects.filter(
                line__allocation__financial_year=year, line__allocation__cost_center__department=center.department,
                shared_department=self.shared_department, section_id=self.section_id, catalogue_item_id=self.catalogue_item_id,
                **({} if self.shared_department else {'school_id': self.school_id}),
                start_date__lte=self.end_date, end_date__gte=self.start_date,
            ).exclude(pk=self.pk).exists()
        else:
            overlaps = any(start <= self.end_date and end >= self.start_date
                           for start, end in cache["overlaps"].get((center.department_id, None if self.shared_department else self.school_id, self.section_id, self.catalogue_item_id), ()))
        if overlaps:
            raise ValidationError("This item already has a budget for these dates.")
        from django.db.models import Sum
        total = (self.line.items.exclude(pk=self.pk).aggregate(total=Sum("amount"))["total"] or 0) if self.line_id else 0
        if total + self.amount > Decimal(str(self.line.amount)):
            raise ValidationError("Item budgets exceed the budget line.")


class BudgetUsageAlert(models.Model):
    """One delivery cursor per item budget and holder, preventing alert floods."""

    budget_item = models.ForeignKey(BudgetItem, on_delete=models.CASCADE, related_name="usage_alerts")
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=20, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["budget_item", "recipient"], name="budget_usage_alert_recipient_unique")]


def budget_document_storage():
    from core.private_storage import private_document_storage
    return private_document_storage()


def budget_document_path(instance, filename):
    from pathlib import Path
    return f"budget_submissions/{uuid4().hex}{Path(filename).suffix.lower()}"


class BudgetSubmission(models.Model):
    """A holder's reviewed document; allocations change only after final approval."""

    title = models.CharField(max_length=150)
    financial_year = models.ForeignKey(FinancialYear, on_delete=models.PROTECT)
    school = models.ForeignKey("departments.School", null=True, blank=True, on_delete=models.PROTECT, related_name="budget_submissions")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    rows = models.JSONField()
    source_file = models.FileField(storage=budget_document_storage, upload_to=budget_document_path, blank=True)
    original_name = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=24, default="Pending Finance")
    decisions = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


class RecordCodeSequence(models.Model):
    """Server-owned identifier counters, locked when reserving a code."""
    prefix = models.CharField(max_length=12, unique=True)
    value = models.PositiveBigIntegerField(default=0)


class ConfigurationChange(models.Model):
    """Versioned proposal; existing business records change only on approval."""

    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        PENDING = "Pending review", "Pending review"
        APPROVED = "Approved", "Approved"
        REJECTED = "Rejected", "Rejected"

    tab = models.CharField(max_length=80)
    record = models.JSONField()
    before = models.JSONField(default=dict, blank=True)
    reason = models.TextField()
    effective = models.DateField()
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.DRAFT
    )
    proposed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="configuration_proposals",
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="configuration_reviews",
    )
    required_reviewers = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="assigned_configuration_reviews"
    )
    approvals = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="approved_configuration_changes"
    )
    review_note = models.TextField(blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["status", "tab"])]

    def __str__(self):
        return f"{self.tab}: {self.record.get('name', self.pk)}"


def document_template_storage():
    from core.private_storage import private_document_storage
    return private_document_storage()


def document_template_path(instance, filename):
    from pathlib import Path

    return f"document_templates/{uuid4().hex}{Path(filename).suffix.lower()}"


class DocumentTemplateFile(models.Model):
    """Immutable uploaded file; approval and metadata belong to ConfigurationChange."""

    file = models.FileField(
        upload_to=document_template_path, storage=document_template_storage
    )
    original_name = models.CharField(max_length=255)
    fields = models.JSONField(default=list)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)


class RetentionPolicy(models.Model):
    """System Admin-configured retention period for an archivable record type."""

    class RecordType(models.TextChoices):
        REQUISITION = (
            "requisitions.requisition",
            "Requisitions and linked procurement documents",
        )
        SUPPLIER = ("suppliers.supplier", "Supplier records")
        CONTRACT = ("contracts.contract", "Contracts")
        CATALOGUE_SUBMISSION = ("catalogue.cataloguesubmission", "Catalogue submissions")
        BUDGET_SUBMISSION = ("configuration.budgetsubmission", "Budget submissions")
        DOCUMENT_TEMPLATE = ("configuration.documenttemplatefile", "Document templates")
        AUDIT_RECORD = ("audit.auditfinding", "Closed audit records")
        DELIVERY_DISCREPANCY = ("stores.deliverydiscrepancy", "Resolved delivery records")

    record_type = models.CharField(
        max_length=100,
        choices=RecordType.choices,
        default=RecordType.REQUISITION,
        unique=True,
    )
    retention_years = models.DecimalField(
        max_digits=6, decimal_places=3, default=Decimal("1.000"),
        validators=[MinValueValidator(Decimal("0.001"))]
    )
    is_active = models.BooleanField(default=True)
    description = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="retention_policies_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="retention_policies_updated",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["record_type"]
        constraints = [
            models.CheckConstraint(
                condition=Q(retention_years__gt=0),
                name="retention_policy_years_positive",
            ),
        ]

    def __str__(self):
        return f"{self.get_record_type_display()}: {self.retention_years} years"


class ArchivedDocument(models.Model):
    """Archive status for a single private file while its owner record remains live."""

    content_type = models.ForeignKey("contenttypes.ContentType", on_delete=models.PROTECT)
    object_id = models.PositiveBigIntegerField()
    field_name = models.CharField(max_length=80)
    record_type = models.CharField(max_length=100)
    original_name = models.CharField(max_length=255, blank=True)
    storage_name = models.CharField(max_length=500)
    archived_at = models.DateTimeField(null=True, blank=True)
    archived_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    archive_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-archived_at", "pk"]
        constraints = [models.UniqueConstraint(fields=["content_type", "object_id", "field_name"], name="archive_document_owner_field_unique")]
        indexes = [models.Index(fields=["record_type", "archived_at"])]
