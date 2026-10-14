from django.contrib import admin

from .models import Supplier


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ("name", "registration_number", "email", "status", "updated_at")
    list_filter = ("status",)
    search_fields = ("name", "registration_number", "email", "contact_person")