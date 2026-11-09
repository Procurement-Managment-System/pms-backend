from django.contrib import admin

from .models import CatalogueCategory, CatalogueItem, CatalogueSubmission


@admin.register(CatalogueCategory)
class CatalogueCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "type", "is_active")
    list_filter = ("type", "is_active")
    search_fields = ("name", "code", "description")


@admin.register(CatalogueItem)
class CatalogueItemAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "code",
        "type",
        "category",
        "category_record",
        "review_status",
        "is_active",
        "updated_at",
    )
    list_filter = (
        "type",
        "review_status",
        "is_active",
        "category_record",
    )
    search_fields = ("name", "code", "description", "category")
    readonly_fields = ("created_at", "updated_at")

    # Publication belongs to the independently reviewed catalogue workflow.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CatalogueSubmission)
class CatalogueSubmissionAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "submitted_by",
        "status",
        "source_name",
        "reviewed_by",
        "created_at",
        "reviewed_at",
    )
    list_filter = ("status", "created_at")
    search_fields = (
        "source_name",
        "submitted_by__username",
        "reviewed_by__username",
    )
    exclude = ("source_file",)
    readonly_fields = (
        "submitted_by",
        "reviewed_by",
        "status",
        "rows",
        "source_name",
        "review_note",
        "created_at",
        "reviewed_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
