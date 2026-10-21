from django.contrib import admin

from .models import Delivery


@admin.register(Delivery)
class DeliveryAdmin(admin.ModelAdmin):
    list_display = (
        "requisition",
        "delivered_at",
        "verification",
        "recorded_by",
        "verified_by",
        "updated_at",
    )
    list_filter = ("verification", "delivered_at")
    search_fields = (
        "requisition__title",
        "notes",
        "problem_report",
        "recorded_by__username",
    )
