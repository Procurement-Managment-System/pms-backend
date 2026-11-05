from rest_framework import serializers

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