from rest_framework import serializers

from .models import (
    EscalationRule,
    FinancialPeriod,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
)


class FinancialPeriodSerializer(serializers.ModelSerializer):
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
            "value_type", getattr(instance, "value_type", SystemSetting.ValueType.STRING)
        )
        if value is not None:
            self._validate_value(value, value_type)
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
            if str(value).strip().lower() not in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
                raise serializers.ValidationError(
                    {"value": "A boolean value is required."}
                )
        elif value_type == SystemSetting.ValueType.JSON:
            try:
                json.loads(value or "null")
            except (TypeError, ValueError):
                raise serializers.ValidationError({"value": "Valid JSON is required."})


class ProcurementRuleSerializer(serializers.ModelSerializer):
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
            "requires_board_approval",
            "currency",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def validate(self, attrs):
        min_amount = attrs.get("min_amount", getattr(self.instance, "min_amount", 0))
        max_amount = attrs.get(
            "max_amount", getattr(self.instance, "max_amount", None)
        )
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


class WorkflowRouteSerializer(serializers.ModelSerializer):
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
            "is_active",
            "stages",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]


class EscalationRuleSerializer(serializers.ModelSerializer):
    route_name = serializers.CharField(source="route.name", read_only=True)
    approval_level_name = serializers.CharField(
        source="approval_level.name", read_only=True
    )

    class Meta:
        model = EscalationRule
        fields = [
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
