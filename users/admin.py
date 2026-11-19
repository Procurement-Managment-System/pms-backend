from django.contrib import admin
from django.contrib.auth.forms import UserChangeForm
from django.contrib.auth.admin import UserAdmin
from django.core.exceptions import ValidationError

from .models import User


class SupplierAwareUserChangeForm(UserChangeForm):
    def clean(self):
        cleaned_data = super().clean()
        groups = cleaned_data.get("groups")
        if groups is None:
            return cleaned_data

        supplier_role = groups.filter(name__iexact="Supplier").exists()
        if supplier_role:
            if (
                self.instance.is_staff
                or self.instance.is_superuser
                or cleaned_data.get("is_staff", False)
                or cleaned_data.get("is_superuser", False)
            ):
                raise ValidationError(
                    {"groups": "Staff and superuser accounts cannot be assigned Supplier."}
                )
            if groups.exclude(name__iexact="Supplier").exists():
                raise ValidationError(
                    {"groups": "A Supplier user cannot also hold an internal role."}
                )
        elif self.instance.pk:
            from suppliers.models import SupplierAccount

            if (
                SupplierAccount.objects.filter(user_id=self.instance.pk).exists()
                and groups.exists()
            ):
                raise ValidationError(
                    {"groups": "Unlink the supplier account before assigning an internal role."}
                )
        return cleaned_data


class SupplierAwareUserAdmin(UserAdmin):
    form = SupplierAwareUserChangeForm


admin.site.register(User, SupplierAwareUserAdmin)
