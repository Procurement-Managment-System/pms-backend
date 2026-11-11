
from django.contrib import admin

from .models import Department, School, CostCenter, DepartmentMembership


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "code",
        "head",
        "is_active",
        "activation_pending",
        "effective_from",
        "created_at",
    )
    list_filter = ("is_active", "activation_pending", "campuses")
    search_fields = ("name", "code", "description", "head__username")
    filter_horizontal = ("campuses",)
    readonly_fields = ("created_by", "created_at", "updated_at")


@admin.register(School)
class SchoolAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "code",
        "region",
        "owner",
        "is_active",
        "activation_pending",
    )
    list_filter = ("region", "is_active", "activation_pending")
    search_fields = ("name", "code", "region", "owner__username")
    readonly_fields = ("created_by", "created_at", "updated_at")


@admin.register(CostCenter)
class CostCenterAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "code",
        "department",
        "owner",
        "is_active",
        "activation_pending",
    )
    list_filter = ("department", "is_active", "activation_pending")
    search_fields = (
        "name",
        "code",
        "department__name",
        "owner__username",
    )
    readonly_fields = ("created_by", "created_at", "updated_at")


@admin.register(DepartmentMembership)
class DepartmentMembershipAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "department",
        "is_active",
        "created_at",
    )
    list_filter = ("department", "is_active")
    search_fields = (
        "user__username",
        "user__first_name",
        "user__last_name",
        "department__name",
        "department__code",
    )
    readonly_fields = ("created_at",)
