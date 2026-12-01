from rest_framework import serializers
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field

from .models import Notification, NotificationEvent, NotificationRule, NotificationTemplate
from .services import notification_action_required
from requisitions.models import Requisition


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
    request_url = serializers.SerializerMethodField()
    action_required = serializers.SerializerMethodField()
    is_overdue = serializers.SerializerMethodField()
    urgency = serializers.SerializerMethodField()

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
            "approval_level", "submission_at", "due_at", "resolved_at",
            "delivery_status", "delivery_attempts", "last_attempt_at", "delivered_at", "last_error",
            "request_url", "action_required", "is_overdue", "urgency",
        ]
        read_only_fields = fields

    def _requisition(self, obj):
        if obj.related_type == "requisitions.Requisition":
            return self.context.get("requisitions", {}).get(obj.related_id)
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_request_url(self, obj):
        from requisitions.services import is_finance_level

        requisition = self._requisition(obj)
        if requisition is None:
            return None
        if obj.event == NotificationEvent.BOARD_ATTENTION_REQUIRED:
            path = reverse("board-requisition-package", kwargs={"pk": requisition.pk})
            return self.context["request"].build_absolute_uri(path)
        if obj.event == NotificationEvent.BOARD_DECISION_RECORDED:
            path = reverse("board-requisition-history", kwargs={"pk": requisition.pk})
            return self.context["request"].build_absolute_uri(path)
        name = "requisition-detail"
        if obj.approval_level_id:
            name = "finance-review-detail" if is_finance_level(obj.approval_level) else "requisition-review-detail"
        path = reverse(name, kwargs={"pk": requisition.pk})
        return self.context["request"].build_absolute_uri(path)

    @extend_schema_field(serializers.BooleanField())
    def get_action_required(self, obj):
        return notification_action_required(
            obj, self._requisition(obj), self.context["request"].user,
            self.context.setdefault("decision_levels", {}),
        )

    @extend_schema_field(serializers.BooleanField())
    def get_is_overdue(self, obj):
        now = self.context.get("now") or timezone.now()
        return bool(obj.due_at and obj.due_at <= now and self.get_action_required(obj))

    @extend_schema_field(serializers.ChoiceField(choices=["normal", "high"]))
    def get_urgency(self, obj):
        requisition = self._requisition(obj)
        return "high" if self.get_is_overdue(obj) or (requisition and requisition.is_emergency) else "normal"


class NotificationFilterSerializer(serializers.Serializer):
    unread = serializers.BooleanField(required=False)
    is_read = serializers.BooleanField(required=False)
    event = serializers.ChoiceField(choices=Notification._meta.get_field("event").choices, required=False)
    overdue = serializers.BooleanField(required=False)
    department = serializers.IntegerField(min_value=1, max_value=9223372036854775807, required=False)
    status = serializers.ChoiceField(choices=Requisition.Status.choices, required=False)
    urgency = serializers.ChoiceField(choices=["normal", "high"], required=False)
    min_age_days = serializers.IntegerField(min_value=0, max_value=36500, required=False)
    max_age_days = serializers.IntegerField(min_value=0, max_value=36500, required=False)

    def validate(self, attrs):
        if attrs.get("min_age_days", 0) > attrs.get("max_age_days", 36500):
            raise serializers.ValidationError("min_age_days cannot exceed max_age_days.")
        if attrs.get("unread") and attrs.get("is_read"):
            raise serializers.ValidationError("unread and is_read cannot both be true.")
        return attrs
