from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from core.record_codes import AutomaticCodeMixin
from approvals.models import ApprovalLevel
from requisitions.models import Requisition

from .budget_alert_settings import HIGH_USAGE_PERCENT, REPEAT_DAYS
from .models import (
    EscalationRule,
    FinancialPeriod,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
    FinancialYear,
    BudgetAllocation,
    BudgetLine,
    ConfigurationChange,
    RetentionPolicy,
)


class FinancialPeriodSerializer(AutomaticCodeMixin, serializers.ModelSerializer):
    code_kind = "period"
    status = serializers.SerializerMethodField(read_only=True)
    term_count = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = FinancialPeriod
        fields = [
            "id",
            "name",
            "code",
            "kind",
            "parent",
            "start_date",
            "end_date",
            "is_closed",
            "status",
            "term_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["status", "term_count", "created_at", "updated_at"]

    def get_status(self, obj):
        return obj.status

    def get_term_count(self, obj):
        return obj.terms.count() if obj.kind == FinancialPeriod.Kind.FINANCIAL_YEAR else None

    def validate(self, attrs):
        instance = self.instance
        kind = attrs.get("kind", getattr(instance, "kind", FinancialPeriod.Kind.FINANCIAL_YEAR))
        start_date = attrs.get("start_date", getattr(instance, "start_date", None))
        end_date = attrs.get("end_date", getattr(instance, "end_date", None))
        parent = attrs.get("parent", getattr(instance, "parent", None))

        if start_date is not None and end_date is not None and start_date >= end_date:
            raise serializers.ValidationError({"start_date": "Start date must be before end date."})

        if start_date is None or end_date is None:
            if instance is not None:
                start_date = start_date or instance.start_date
                end_date = end_date or instance.end_date
            else:
                raise serializers.ValidationError({"__all__": "Start date and end date are required."})

        if kind == FinancialPeriod.Kind.BUDGET_PERIOD:
            parent_period = parent
            if parent_period is None and instance is not None:
                parent_period = instance.parent
            if parent_period is None:
                raise serializers.ValidationError({"parent": "Budget periods require a parent financial year."})
            if parent_period.kind != FinancialPeriod.Kind.FINANCIAL_YEAR:
                raise serializers.ValidationError({"parent": "Parent must be a financial year."})
            if start_date < parent_period.start_date or end_date > parent_period.end_date:
                raise serializers.ValidationError({"__all__": "Budget period must fall within its parent financial year."})

            queryset = FinancialPeriod.objects.filter(kind=FinancialPeriod.Kind.BUDGET_PERIOD, parent=parent_period).exclude(pk=getattr(instance, "pk", None))
            for period in queryset:
                if start_date < period.end_date and period.start_date < end_date:
                    raise serializers.ValidationError({"__all__": "Budget periods under the same year cannot overlap."})
        else:
            if parent is not None:
                raise serializers.ValidationError({"parent": "Financial years cannot have a parent."})
            queryset = FinancialPeriod.objects.filter(kind=FinancialPeriod.Kind.FINANCIAL_YEAR).exclude(pk=getattr(instance, "pk", None))
            for period in queryset:
                if start_date < period.end_date and period.start_date < end_date:
                    raise serializers.ValidationError({"__all__": "Financial years cannot overlap."})

        if instance is not None and instance.kind == FinancialPeriod.Kind.FINANCIAL_YEAR:
            for term in instance.terms.all():
                if term.start_date < start_date or term.end_date > end_date:
                    raise serializers.ValidationError({"end_date": "Parent financial year dates cannot exclude existing terms."})

        return attrs


class SystemSettingSerializer(serializers.ModelSerializer):
    value_type_display = serializers.CharField(
        source="get_value_type_display", read_only=True
    )
    group_display = serializers.CharField(source="get_group_display", read_only=True)

    class Meta:
        model = SystemSetting
        fields = [
            "id",
            "key",
            "label",
            "value",
            "value_type",
            "value_type_display",
            "group",
            "group_display",
            "description",
            "is_editable",
            "is_secret",
            "updated_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["updated_by", "created_at", "updated_at"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.is_secret and data.get("value"):
            data["value"] = "********"
        return data

    def validate(self, attrs):
        instance = self.instance
        if instance and not instance.is_editable:
            if "value" in attrs and attrs["value"] != instance.value:
                raise serializers.ValidationError(
                    {"value": "This setting is not editable."}
                )
        value = attrs.get("value")
        value_type = attrs.get(
            "value_type",
            getattr(instance, "value_type", SystemSetting.ValueType.STRING),
        )
        if value is not None:
            self._validate_value(value, value_type)
        key = attrs.get("key", getattr(instance, "key", None))
        if key in {HIGH_USAGE_PERCENT, REPEAT_DAYS}:
            setting = SystemSetting(
                key=key, value=attrs.get("value", getattr(instance, "value", "")), value_type=value_type,
            )
            try:
                setting.clean()
            except DjangoValidationError as error:
                raise serializers.ValidationError(error.message_dict) from error
        if attrs.get('key', getattr(instance, 'key', None)) == 'emergency_deadline_days':
            configured = value if value is not None else getattr(instance, 'value', '')
            if value_type != SystemSetting.ValueType.INTEGER or not str(configured).isdigit() or int(configured) > 3650:
                raise serializers.ValidationError({'value': 'Enter a whole number between 0 and 3650 calendar days.'})
        from invoices.services import TOLERANCE_SETTING

        if attrs.get("key", getattr(instance, "key", None)) == TOLERANCE_SETTING:
            from decimal import Decimal, InvalidOperation

            if value_type != SystemSetting.ValueType.DECIMAL:
                raise serializers.ValidationError({"value_type": "Invoice tolerance must use a decimal setting."})
            try:
                tolerance = Decimal(value if value is not None else getattr(instance, "value", ""))
            except (InvalidOperation, TypeError, ValueError):
                tolerance = None
            if tolerance is None or not tolerance.is_finite() or tolerance < 0:
                raise serializers.ValidationError({"value": "Enter a finite nonnegative tolerance percentage."})
        return attrs


    @staticmethod
    def _validate_value(value, value_type):
        import json
        from decimal import Decimal, InvalidOperation

        if value_type == SystemSetting.ValueType.INTEGER:
            try:
                int(value)
            except (TypeError, ValueError):
                raise serializers.ValidationError(
                    {"value": "A whole number is required."}
                )
        elif value_type == SystemSetting.ValueType.DECIMAL:
            try:
                Decimal(value)
            except (InvalidOperation, TypeError, ValueError):
                raise serializers.ValidationError({"value": "A decimal is required."})
        elif value_type == SystemSetting.ValueType.BOOLEAN:
            if str(value).strip().lower() not in {
                "1",
                "0",
                "true",
                "false",
                "yes",
                "no",
                "on",
                "off",
            }:
                raise serializers.ValidationError(
                    {"value": "A boolean value is required."}
                )
        elif value_type == SystemSetting.ValueType.JSON:
            try:
                json.loads(value or "null")
            except (TypeError, ValueError):
                raise serializers.ValidationError({"value": "Valid JSON is required."})


class RetentionPolicySerializer(serializers.ModelSerializer):
    record_type_display = serializers.CharField(
        source="get_record_type_display", read_only=True
    )

    class Meta:
        model = RetentionPolicy
        fields = [
            "id",
            "record_type",
            "record_type_display",
            "retention_years",
            "is_active",
            "description",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "record_type",
            "record_type_display",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]


class RequisitionArchiveRequestSerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, allow_blank=True, max_length=2000)


class ArchivedRequisitionSerializer(serializers.ModelSerializer):
    request_type = serializers.CharField(read_only=True)
    status = serializers.CharField(read_only=True)
    payment_status = serializers.CharField(read_only=True)
    requester_name = serializers.SerializerMethodField()
    department_name = serializers.CharField(
        source="department.name", read_only=True, default=None
    )
    archived_by_name = serializers.SerializerMethodField()
    status_display = serializers.CharField(
        source="get_status_display", read_only=True
    )
    payment_status_display = serializers.CharField(
        source="get_payment_status_display", read_only=True
    )
    is_archived = serializers.BooleanField(read_only=True)

    class Meta:
        model = Requisition
        fields = [
            "id",
            "title",
            "request_type",
            "status",
            "status_display",
            "requester_name",
            "department_name",
            "payment_status",
            "payment_status_display",
            "is_legal_hold",
            "legal_hold_reason",
            "archive_reason",
            "archived_at",
            "archived_by",
            "archived_by_name",
            "is_archived",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_requester_name(self, obj) -> str:
        if obj.requester is None:
            return None
        return obj.requester.get_full_name().strip() or obj.requester.get_username()

    def get_archived_by_name(self, obj) -> str:
        if obj.archived_by is None:
            return None
        return obj.archived_by.get_full_name().strip() or obj.archived_by.get_username()


class RequisitionArchiveEligibilitySerializer(ArchivedRequisitionSerializer):
    eligible = serializers.BooleanField(read_only=True)
    reasons = serializers.ListField(child=serializers.CharField(), read_only=True)
    retention_years = serializers.DecimalField(max_digits=6, decimal_places=3, read_only=True, allow_null=True)
    age_days = serializers.IntegerField(read_only=True, allow_null=True)
    last_activity_at = serializers.DateTimeField(read_only=True, allow_null=True)
    eligible_on = serializers.DateField(read_only=True, allow_null=True)

    class Meta(ArchivedRequisitionSerializer.Meta):
        fields = ArchivedRequisitionSerializer.Meta.fields + [
            "eligible",
            "reasons",
            "retention_years",
            "age_days",
            "last_activity_at",
            "eligible_on",
        ]
        read_only_fields = fields


class ProcurementRuleSerializer(AutomaticCodeMixin, serializers.ModelSerializer):
    code_kind = "procurement"
    procurement_method_display = serializers.CharField(
        source="get_procurement_method_display", read_only=True
    )

    class Meta:
        model = ProcurementRule
        fields = [
            "id",
            "name",
            "code",
            "description",
            "procurement_method",
            "procurement_method_display",
            "min_amount",
            "max_amount",
            "requires_rfq",
            "minimum_quotes",
            "minimum_evaluation_committee_members",
            "requires_board_approval",
            "currency",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def validate(self, attrs):
        min_amount = attrs.get("min_amount", getattr(self.instance, "min_amount", 0))
        max_amount = attrs.get("max_amount", getattr(self.instance, "max_amount", None))
        if max_amount is not None and max_amount < min_amount:
            raise serializers.ValidationError(
                {"max_amount": "Maximum amount cannot be less than minimum amount."}
            )
        return attrs


class WorkflowRouteStageSerializer(serializers.ModelSerializer):
    approval_level_name = serializers.CharField(
        source="approval_level.name", read_only=True
    )

    class Meta:
        model = WorkflowRouteStage
        fields = [
            "id",
            "route",
            "name",
            "order",
            "approval_level",
            "approval_level_name",
            "is_parallel",
            "is_required",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]


class WorkflowRouteSerializer(AutomaticCodeMixin, serializers.ModelSerializer):
    code_kind = "route"
    stages = WorkflowRouteStageSerializer(many=True, read_only=True)
    requisition_type_display = serializers.CharField(
        source="get_requisition_type_display", read_only=True
    )

    class Meta:
        model = WorkflowRoute
        fields = [
            "id",
            "name",
            "code",
            "requisition_type",
            "requisition_type_display",
            "description",
            "is_emergency_path",
            "is_exception_path",
            "selection_priority", "requester_role", "requester_department",
            "is_active",
            "stages",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def validate(self, attrs):
        emergency = attrs.get("is_emergency_path", getattr(self.instance, "is_emergency_path", False))
        exception = attrs.get("is_exception_path", getattr(self.instance, "is_exception_path", False))
        if emergency and exception:
            raise serializers.ValidationError({"is_exception_path": "A route cannot be both emergency and exception-only."})
        return attrs


class EscalationRuleSerializer(serializers.ModelSerializer):
    route_name = serializers.CharField(source="route.name", read_only=True)
    approval_level_name = serializers.CharField(
        source="approval_level.name", read_only=True
    )

    class Meta:
        model = EscalationRule
        fields = [
            "scope",
            "transfer_approval",
            "id",
            "name",
            "route",
            "route_name",
            "approval_level",
            "approval_level_name",
            "escalate_after_hours",
            "escalate_to_role",
            "notify_delegator",
            "description",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]


class FinancialYearSerializer(serializers.ModelSerializer):
    class Meta:
        model = FinancialYear
        fields = ["id", "name", "start_date", "end_date", "is_closed"]

    def validate(self, attrs):
        start = attrs.get("start_date", getattr(self.instance, "start_date", None))
        end = attrs.get("end_date", getattr(self.instance, "end_date", None))
        if start and end and start > end:
            raise serializers.ValidationError(
                {"end_date": "End date must follow the start date."}
            )
        years = FinancialYear.objects.filter(start_date__lte=end, end_date__gte=start)
        if self.instance:
            years = years.exclude(pk=self.instance.pk)
        if years.exists():
            raise serializers.ValidationError("Financial years cannot overlap.")
        return attrs


class BudgetAllocationSerializer(serializers.ModelSerializer):
    amount = serializers.DecimalField(max_digits=16, decimal_places=2, min_value=Decimal("0.01"))

    class Meta:
        model = BudgetAllocation
        fields = ["id", "cost_center", "financial_year", "amount"]

    def validate(self, attrs):
        year = attrs.get(
            "financial_year", getattr(self.instance, "financial_year", None)
        )
        if year and year.is_closed:
            raise serializers.ValidationError(
                {"financial_year": "A closed financial year cannot be changed."}
            )
        if self.instance:
            from django.db.models import Sum

            if (self.instance.lines.filter(items__isnull=False).exists()
                    and (attrs.get("cost_center", self.instance.cost_center) != self.instance.cost_center
                         or year != self.instance.financial_year)):
                raise serializers.ValidationError("An item budget's school and financial year cannot be moved.")
            total = self.instance.lines.aggregate(total=Sum("amount"))["total"] or 0
            if attrs.get("amount", self.instance.amount) < total:
                raise serializers.ValidationError(
                    {"amount": "Allocation cannot fall below its budget line total."}
                )
        return attrs


class BudgetLineSerializer(AutomaticCodeMixin, serializers.ModelSerializer):
    code_kind = "budgetline"
    amount = serializers.DecimalField(max_digits=16, decimal_places=2, min_value=Decimal("0.01"))

    class Meta:
        model = BudgetLine
        fields = ["id", "allocation", "name", "code", "gl_code", "amount"]

    def validate_name(self, value):
        from core.procurement_policy import is_payroll
        if is_payroll(value):
            raise serializers.ValidationError('Salaries and allowances are not procurement budgets.')
        return value.strip()

    def validate(self, attrs):
        from django.db.models import Sum

        allocation = attrs.get("allocation", getattr(self.instance, "allocation", None))
        if not allocation:
            return attrs
        if allocation.financial_year.is_closed:
            raise serializers.ValidationError(
                {"allocation": "The allocation belongs to a closed financial year."}
            )
        lines = allocation.lines.all()
        if self.instance:
            lines = lines.exclude(pk=self.instance.pk)
            item_total = self.instance.items.aggregate(total=Sum("amount"))["total"] or 0
            if item_total and allocation != self.instance.allocation:
                raise serializers.ValidationError("An item budget cannot be moved to another allocation.")
            if attrs.get("amount", self.instance.amount) < item_total:
                raise serializers.ValidationError("Amount is below the item budget total.")
        total = lines.aggregate(total=Sum("amount"))["total"] or 0
        if (
            total + attrs.get("amount", getattr(self.instance, "amount", 0))
            > allocation.amount
        ):
            raise serializers.ValidationError(
                {"amount": "Budget lines cannot exceed their parent allocation."}
            )
        return attrs


class WorkspaceRecordSerializer(serializers.Serializer):
    id = serializers.CharField(max_length=100)
    name = serializers.CharField(max_length=150)
    scope = serializers.CharField(max_length=120)
    owner = serializers.CharField(max_length=150)
    value = serializers.CharField(allow_blank=True)
    status = serializers.CharField(required=False, default="Active")
    kind = serializers.ChoiceField(choices=["School", "Department"], required=False)
    code = serializers.CharField(max_length=50, required=False, allow_blank=True)
    budget = serializers.DecimalField(
        max_digits=16, decimal_places=2, min_value=0, required=False, allow_null=True
    )
    reserved = serializers.DecimalField(
        max_digits=16, decimal_places=2, required=False, allow_null=True, read_only=True
    )
    spent = serializers.DecimalField(
        max_digits=16, decimal_places=2, required=False, allow_null=True, read_only=True
    )
    min = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False
    )
    max = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True
    )
    quotes = serializers.IntegerField(min_value=1, max_value=100, required=False)
    method = serializers.ChoiceField(
        choices=["direct", "rfq", "open_tender", "restricted_tender", "single_source"],
        required=False,
    )
    deadline = serializers.IntegerField(min_value=1, max_value=720, required=False)
    details = serializers.JSONField(required=False, default=dict)

    def validate_details(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError(
                "Configuration details must be an object."
            )
        # Credentials stay in server environment settings, never in configuration JSON.
        import json
        import re

        if re.search(
            r'"(?:password|secret|api_key|access_token|client_secret)"\s*:',
            json.dumps(value),
            re.I,
        ):
            raise serializers.ValidationError(
                "Store credentials in server environment settings."
            )
        return value


class WorkspaceStageSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=150)
    order = serializers.IntegerField(min_value=1)
    approval_level = serializers.PrimaryKeyRelatedField(
        queryset=ApprovalLevel.objects.filter(is_active=True)
    )
    is_parallel = serializers.BooleanField(default=False)
    is_required = serializers.BooleanField(default=True)


CATALOGUE_TAB = "Catalogue & categories"


class ConfigurationChangeSerializer(serializers.ModelSerializer):
    reason = serializers.CharField(required=False, allow_blank=True)
    can_review = serializers.SerializerMethodField()
    approval_route = serializers.SerializerMethodField()
    id = serializers.CharField(read_only=True)
    record = WorkspaceRecordSerializer()
    # Catalogue categories have no effective date: they apply when approved.
    effective = serializers.DateField(required=False)
    proposed_by_name = serializers.SerializerMethodField()
    reviewed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ConfigurationChange
        fields = [
            "id",
            "tab",
            "record",
            "reason",
            "effective",
            "status",
            "proposed_by",
            "proposed_by_name",
            "reviewed_by",
            "reviewed_by_name",
            "review_note",
            "can_review",
            "approval_route",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "status",
            "proposed_by",
            "proposed_by_name",
            "reviewed_by",
            "reviewed_by_name",
            "review_note",
            "created_at",
            "updated_at",
        ]

    def get_can_review(self, obj):
        from .services import can_review_configuration
        request = self.context.get("request")
        return can_review_configuration(obj, request.user if request else self.context.get("user"))

    def get_approval_route(self, obj):
        if obj.tab == "Catalogue & categories":
            return "Finance"
        if obj.tab == "Schools & departments":
            return "Chief Financial Officer" if obj.record.get("kind") == "School" else "Head of school"
        if obj.tab in {"Cost centres", "Budget lines"}:
            return "Budget Holder"
        return "System administrator · no approval required"

    def get_proposed_by_name(self, obj):
        return (
            (obj.proposed_by.get_full_name() or obj.proposed_by.get_username())
            if obj.proposed_by
            else ""
        )

    def get_reviewed_by_name(self, obj):
        return (
            (obj.reviewed_by.get_full_name() or obj.reviewed_by.get_username())
            if obj.reviewed_by
            else ""
        )

    def validate(self, attrs):
        from .services import prepare_workspace_change
        from django.core.serializers.json import DjangoJSONEncoder
        import json

        if self.instance and self.instance.status != ConfigurationChange.Status.DRAFT:
            raise serializers.ValidationError("Only drafts can be edited.")
        tab = attrs.get("tab", getattr(self.instance, "tab", ""))
        record = attrs.get("record", getattr(self.instance, "record", {}))
        # DecimalField returns Decimal; store the same exact value as a JSON string.
        record = json.loads(json.dumps(record, cls=DjangoJSONEncoder))
        from .services import _binding, organisation_today
        from core.record_codes import CODE_MODELS, reserve_record_code
        if tab == CATALOGUE_TAB:
            # A category has no effective date or scope: it applies everywhere once approved.
            attrs["effective"] = organisation_today()
            record["scope"] = "All schools"
            details = record.get("details")
            if isinstance(details, dict):
                for key in ("availability", "school_types"):
                    details.pop(key, None)
        elif "effective" not in attrs and not self.instance:
            raise serializers.ValidationError({"effective": "Enter the date this change takes effect."})
        prefix, _ = _binding(tab, record)
        code_kind = "school" if prefix == "campus" else prefix
        import re
        if not self.instance and code_kind in CODE_MODELS and ":" not in record.get("id", "") and record.get("code") and re.fullmatch(rf"{CODE_MODELS[code_kind][1]}-\d+", record["code"]):
            assigned = reserve_record_code(code_kind, for_proposal=True)
            if assigned != record["code"]:
                raise serializers.ValidationError({"code": "This code is no longer available. Review the refreshed code and send again."})
        if code_kind in CODE_MODELS and not record.get("code"):
            record["code"] = reserve_record_code(code_kind, for_proposal=True)
        if tab in {"Schools & departments", "Cost centres"}:
            effective = attrs.get("effective", getattr(self.instance, "effective", None))
            if effective:
                record.setdefault("details", {})["effective_from"] = effective.isoformat()
                record["status"] = "Active" if effective <= organisation_today() else "Inactive"
        from .services import _target, set_effective_state

        set_effective_state(
            tab,
            record,
            attrs.get("effective", getattr(self.instance, "effective", organisation_today())),
            _target(tab, record) is not None,
        )
        before = prepare_workspace_change(tab, record)
        if tab == "Document templates":
            record.setdefault("details", {})["effective_from"] = attrs.get(
                "effective", getattr(self.instance, "effective", organisation_today())
            ).isoformat()
        if before and not attrs.get("reason", getattr(self.instance, "reason", "")).strip():
            raise serializers.ValidationError({"reason": "Explain why this record is being changed."})
        if not before and not attrs.get("reason"):
            attrs["reason"] = f"Created {record.get('kind', tab).lower()}."
        attrs.update(record=record, before=before)
        return attrs


class ConfigurationReviewSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["submit", "approve", "reject", "apply"])
    note = serializers.CharField(required=False, allow_blank=True, max_length=2000)


class RouteSimulationSerializer(serializers.Serializer):
    amount = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=Decimal("0.01")
    )
    available = serializers.DecimalField(
        max_digits=16, decimal_places=2, min_value=0, required=False
    )
    cost_center_id = serializers.IntegerField(min_value=1, required=False)
    financial_year_id = serializers.IntegerField(min_value=1, required=False)
    scope = serializers.CharField(max_length=120, required=False, default="All schools")
    eligible = serializers.BooleanField(default=True)
    emergency = serializers.BooleanField(default=False)
    requester_id = serializers.IntegerField(min_value=1, required=False)
    department_id = serializers.IntegerField(min_value=1, required=False)
    required_date = serializers.DateField(required=False, allow_null=True)
    requisition_type = serializers.ChoiceField(
        choices=["goods", "services", "mixed", "any"], default="any"
    )


class NotificationPreviewSerializer(serializers.Serializer):
    subject = serializers.CharField(max_length=255, allow_blank=True)
    body = serializers.CharField(max_length=20000)
    context = serializers.DictField(
        child=serializers.CharField(max_length=2000), default=dict
    )
    send = serializers.BooleanField(default=False)
