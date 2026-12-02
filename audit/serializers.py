from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .finance import related_requisition
from .models import AuditLog


class AuditLogSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = AuditLog
        fields = [
            "id",
            "actor",
            "actor_name",
            "actor_name_snapshot",
            "actor_role",
            "actor_roles",
            "action",
            "module",
            "object_type",
            "object_id",
            "object_repr",
            "details",
            "changes",
            "status",
            "ip_address",
            "user_agent",
            "created_at",
        ]
        read_only_fields = fields

    def get_actor_name(self, obj):
        if obj.actor is not None:
            return obj.actor.get_full_name() or obj.actor.get_username()
        return obj.actor_name_snapshot or None


class FinanceAuditFilterSerializer(serializers.Serializer):
    date_from = serializers.DateField(required=False, help_text="First included Kampala date.")
    date_to = serializers.DateField(required=False, help_text="Last included Kampala date.")
    actor = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    action = serializers.CharField(required=False, max_length=32)
    module = serializers.CharField(required=False, max_length=100)
    requisition_reference = serializers.RegexField(r"(?i)\AREQ-[0-9]+\Z", required=False, max_length=32)
    object_type = serializers.CharField(required=False, max_length=100)
    object_id = serializers.CharField(required=False, max_length=64)
    search = serializers.CharField(required=False, max_length=255)

    def validate_requisition_reference(self, value):
        requisition_id = int(value[4:])
        if not 0 < requisition_id <= 2**63 - 1:
            raise serializers.ValidationError("Use a valid requisition reference.")
        return requisition_id

    def validate(self, attrs):
        start = attrs.get("date_from")
        end = attrs.get("date_to")
        if start and end and start > end:
            raise serializers.ValidationError({"date_to": "Use a date on or after the start date."})
        return attrs


class FinanceAuditRequisitionSerializer(serializers.Serializer):
    reference = serializers.CharField()
    title = serializers.CharField()
    department = serializers.CharField(allow_null=True)
    status = serializers.CharField()


class FinanceAuditDetailSerializer(AuditLogSerializer):
    requisition = serializers.SerializerMethodField()

    class Meta(AuditLogSerializer.Meta):
        fields = [
            field for field in AuditLogSerializer.Meta.fields
            if field not in ("ip_address", "user_agent")
        ] + ["requisition"]
        read_only_fields = fields

    def get_actor_name(self, obj) -> str | None:
        return super().get_actor_name(obj)

    @extend_schema_field(FinanceAuditRequisitionSerializer(allow_null=True))
    def get_requisition(self, obj):
        requisition = related_requisition(obj)
        if requisition is None:
            return None
        data = {
            "reference": f"REQ-{requisition.pk:04d}",
            "title": requisition.title,
            "department": requisition.department.name if requisition.department else None,
            "status": requisition.status,
        }
        return FinanceAuditRequisitionSerializer(data).data
