from django.contrib import admin

from .models import CatalogueItem


@admin.register(CatalogueItem)
class CatalogueItemAdmin(admin.ModelAdmin):
    list_display = ("name", "type", "category", "is_active", "updated_at")
    list_filter = ("type", "is_active", "category")
    search_fields = ("name", "description", "category")

    # Publication belongs to the independently reviewed catalogue workflow.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
