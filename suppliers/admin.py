from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError

from .models import Supplier, SupplierAccount


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ("name", "registration_number", "email", "status", "updated_at")
    list_filter = ("status",)
    search_fields = ("name", "registration_number", "email", "contact_person")


@admin.register(SupplierAccount)
class SupplierAccountAdmin(admin.ModelAdmin):
    class SupplierAccountForm(forms.ModelForm):
        class Meta:
            model = SupplierAccount
            fields = "__all__"

        def clean(self):
            cleaned_data = super().clean()
            user = cleaned_data.get("user")
            if user is None:
                return cleaned_data
            if user.is_staff or user.is_superuser:
                raise ValidationError(
                    {"user": "Staff and superuser accounts cannot be linked as suppliers."}
                )
            if not user.groups.filter(name__iexact="Supplier").exists():
                raise ValidationError(
                    {"user": "The user must be assigned to the Supplier group."}
                )
            if user.groups.exclude(name__iexact="Supplier").exists():
                raise ValidationError(
                    {"user": "A Supplier user cannot also hold an internal role."}
                )
            return cleaned_data

    form = SupplierAccountForm
    list_display = ("user", "supplier", "is_primary", "created_at")
    list_filter = ("is_primary",)
    search_fields = ("user__username", "user__email", "supplier__name")