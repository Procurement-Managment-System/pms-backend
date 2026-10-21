from django.contrib import admin

from .models import Notification, NotificationRule, NotificationTemplate


@admin.register(NotificationTemplate)
class NotificationTemplateAdmin(admin.ModelAdmin):
    list_display = ("name", "event", "channel", "is_active")
    list_filter = ("event", "channel", "is_active")
    search_fields = ("name", "subject_template", "body_template")


@admin.register(NotificationRule)
class NotificationRuleAdmin(admin.ModelAdmin):
    list_display = ("name", "event", "template", "is_active")
    list_filter = ("event", "is_active")
    search_fields = ("name", "recipient_roles")


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ("created_at", "recipient", "event", "title", "is_read")
    list_filter = ("event", "channel", "is_read")
    search_fields = ("title", "message")
