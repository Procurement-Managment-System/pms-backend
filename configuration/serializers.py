from rest_framework import serializers

from .models import (
    EscalationRule,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
)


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
