from rest_framework import serializers

from .models import Notification, NotificationRule, NotificationTemplate


class NotificationTemplateSerializer(serializers.ModelSerializer):
    event_display = serializers.CharField(source="get_event_display", read_only=True)

    class Meta:
        model = NotificationTemplate
        fields = [
            "id",
            "name",
            "event",
            "event_display",
            "channel",
            "subject_template",
            "body_template",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]


class NotificationRuleSerializer(serializers.ModelSerializer):
    event_display = serializers.CharField(source="get_event_display", read_only=True)
    template_name = serializers.CharField(source="template.name", read_only=True)
    roles = serializers.SerializerMethodField()

    class Meta:
        model = NotificationRule
        fields = [
            "id",
            "name",
            "event",
            "event_display",
            "template",
            "template_name",
            "recipient_roles",
            "roles",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def validate(self, attrs):
        template = attrs.get("template")
        event = attrs.get("event") or getattr(self.instance, "event", None)
        if template and event and template.event != event:
            raise serializers.ValidationError(
                {"template": "Template event must match the rule event."}
            )
        return attrs

    def get_roles(self, obj):
        return obj.role_list()


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = [
            "id",
            "event",
            "title",
            "message",
            "channel",
            "related_type",
            "related_id",
            "is_read",
            "read_at",
            "created_at",
        ]
        read_only_fields = fields
