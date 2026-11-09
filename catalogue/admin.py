from django.contrib import admin

from .models import CatalogueCategory, CatalogueItem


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
        "review_status",
        "is_active",
        "updated_at",
    )
    list_filter = ("type", "review_status", "is_active", "category")
    search_fields = ("name", "code", "description", "category")
    readonly_fields = ("created_at", "updated_at")
