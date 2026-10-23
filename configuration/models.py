from datetime import date

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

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
        today = date.today()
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
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class WorkflowRouteStage(models.Model):
    """An ordered approval stage belonging to a workflow route."""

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
