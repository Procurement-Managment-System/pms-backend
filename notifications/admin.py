from django.contrib import admin

from .models import Notification, NotificationRule, NotificationTemplate


@admin.register(NotificationTemplate)
class NotificationTemplateAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "event",
        "channel",
        "is_active",
        "updated_at",
    )
    list_filter = ("event", "channel", "is_active")
    search_fields = ("name", "subject_template", "body_template")
    readonly_fields = ("created_at", "updated_at")


@admin.register(NotificationRule)
class NotificationRuleAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "event",
        "template",
        "recipient_roles",
        "is_active",
        "updated_at",
    )
    list_filter = ("event", "is_active")
    search_fields = ("name", "recipient_roles")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "recipient",
        "event",
        "title",
        "channel",
        "delivery_status",
        "is_read",
    )
    list_filter = (
        "event",
        "channel",
        "delivery_status",
        "is_read",
        "created_at",
    )
    search_fields = (
        "title",
        "message",
        "recipient__username",
        "related_type",
        "related_id",
    )
    readonly_fields = (
        "recipient",
        "event",
        "title",
        "message",
        "channel",
        "related_type",
        "related_id",
        "approval_level",
        "submission_at",
        "due_at",
        "resolved_at",
        "deduplication_key",
        "delivery_status",
        "delivery_attempts",
        "last_attempt_at",
        "delivered_at",
        "last_error",
        "is_read",
        "read_at",
        "created_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
