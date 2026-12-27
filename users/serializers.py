from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from rest_framework import serializers
import base64
import binascii

User = get_user_model()


def validate_role_assignment(user, group):
    """Keep supplier identities separate from all internal role groups."""
    has_supplier_group = bool(
        user.pk and user.groups.filter(name__iexact="Supplier").exists()
    )
    has_supplier_account = False
    if user.pk:
        from suppliers.models import SupplierAccount

        has_supplier_account = SupplierAccount.objects.filter(user_id=user.pk).exists()

    if group is not None and group.name.casefold() == "supplier":
        if user.is_staff or user.is_superuser:
            raise serializers.ValidationError(
                {"role": "Staff and superuser accounts cannot be assigned the Supplier role."}
            )
        if user.pk and user.groups.exclude(name__iexact="Supplier").exists():
            raise serializers.ValidationError(
                {"role": "Remove the existing internal role before assigning Supplier."}
            )
    elif group is not None and (has_supplier_group or has_supplier_account):
        raise serializers.ValidationError(
            {"role": "Unlink the supplier account and remove the Supplier role before assigning an internal role."}
        )
    elif group is None and has_supplier_account:
        raise serializers.ValidationError(
            {"role": "Unlink the supplier account before removing the Supplier role."}
        )


class PersonalProfileSerializer(serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()
    photo_url = serializers.CharField(required=False, allow_blank=True, max_length=300000)

    class Meta:
        model = User
        fields = ('username', 'email', 'first_name', 'last_name', 'full_name', 'phone', 'photo_url')

    def get_full_name(self, user):
        return user.get_full_name() or user.get_username()

    def validate_photo_url(self, value):
        if not value:
            return ''
        prefix = 'data:image/jpeg;base64,'
        if not value.startswith(prefix):
            raise serializers.ValidationError('Upload a prepared JPEG profile photo.')
        try:
            image = base64.b64decode(value[len(prefix):], validate=True)
        except (ValueError, binascii.Error):
            raise serializers.ValidationError('Invalid profile photo.')
        if not image.startswith(b'\xff\xd8\xff') or not image.endswith(b'\xff\xd9'):
            raise serializers.ValidationError('Invalid JPEG profile photo.')
        return value


class RoleField(serializers.Field):
    """Accept a group id or group name on input and return the group name on output."""

    def get_attribute(self, instance):
        group = instance.groups.order_by("name").first()
        if group is None:
            return None
        return group.name

    def to_representation(self, value):
        if value is None or value == "":
            return None
        if isinstance(value, Group):
            return value.name
        return str(value)

    def to_internal_value(self, data):
        if data is None or data == "":
            return None
        return data



class RoleSerializer(serializers.ModelSerializer):
    user_count = serializers.SerializerMethodField()

    class Meta:
        model = Group
        fields = ["id", "name", "user_count"]

    def get_user_count(self, obj):
        return obj.user_set.count()

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("A role name is required.")
        existing = Group.objects.filter(name__iexact=value)
        if self.instance is not None:
            existing = existing.exclude(pk=self.instance.pk)
        if existing.exists():
            raise serializers.ValidationError("A role with this name already exists.")
        return value
    
    
class UserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False, allow_blank=False)
    role = RoleField(required=False, allow_null=True)
    roles = serializers.SlugRelatedField(
        source="groups", slug_field="name", queryset=Group.objects.all(), many=True, required=False,
    )
    full_name = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    permissions = serializers.SerializerMethodField()
    is_staff = serializers.BooleanField(write_only=True, required=False, default=False)
    is_superuser = serializers.BooleanField(write_only=True, required=False, default=False)

    class Meta:
        model = User
        fields = (
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "full_name",
            "password",
            "role",
            "roles",
            "permissions",
            "status",
            "is_active",
            "date_joined",
            "last_login",
            "is_staff",
            "is_superuser",
        )
        read_only_fields = ("id", "date_joined", "last_login", "full_name", "status", "permissions")

    def get_permissions(self, obj: User) -> list[str]:
        """The PMS permissions the account holds (what the roles amount to)."""
        from shared_auth.grants import pms_permissions

        return sorted(pms_permissions(obj))

    def get_full_name(self, obj: User) -> str:
        return obj.get_full_name() or obj.get_username()

    def get_status(self, obj: User) -> str:
        if obj.is_active:
            return "active"
        if obj.last_login is None:
            return "pending"
        return "inactive"

    def validate_email(self, value):
        cleaned = (value or "").strip().lower()
        if not cleaned:
            raise serializers.ValidationError("Email is required.")
        if User.objects.filter(email__iexact=cleaned).exclude(pk=self.instance.pk if self.instance else None).exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return cleaned

    def validate_username(self, value):
        cleaned = (value or "").strip()
        if not cleaned:
            raise serializers.ValidationError("Username is required.")
        if User.objects.filter(username__iexact=cleaned).exclude(pk=self.instance.pk if self.instance else None).exists():
            raise serializers.ValidationError("A user with this username already exists.")
        return cleaned

    def validate_password(self, value):
        if value in (None, ""):
            return value
        validate_password(value)
        return value

    def _resolve_role(self, value):
        if value in (None, ""):
            return None
        if isinstance(value, int):
            return Group.objects.filter(id=value).first()
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return None
            try:
                group_id = int(value)
            except (TypeError, ValueError):
                group_id = None
            if group_id is not None:
                return Group.objects.filter(id=group_id).first()
            return Group.objects.filter(name__iexact=value).first()
        return None

    def validate(self, attrs):
        if "groups" in attrs:
            if "role" in attrs:
                raise serializers.ValidationError({"roles": "Send either role or roles."})
            groups = attrs["groups"]
            if any(group.name.casefold() == "supplier" for group in groups) and len(set(groups)) > 1:
                raise serializers.ValidationError({"roles": "Supplier access must be assigned on its own."})
            for group in groups or [None]:
                validate_role_assignment(self.instance or User(), group)
        if "role" in attrs:
            role_value = attrs["role"]
            group = self._resolve_role(role_value)
            if role_value not in (None, "") and group is None:
                raise serializers.ValidationError(
                    {"role": "The selected role does not exist."}
                )
            validate_role_assignment(self.instance or User(), group)
        return attrs

    def _assign_role(self, user, role_value):
        group = self._resolve_role(role_value)
        if role_value not in (None, "") and group is None:
            raise serializers.ValidationError({"role": "The selected role does not exist."})
        validate_role_assignment(user, group)
        if group is not None:
            user.groups.set([group])
        elif user.pk is not None:
            user.groups.clear()

    @transaction.atomic
    def create(self, validated_data):
        role_value = validated_data.pop("role", None)
        groups = validated_data.pop("groups", None)
        validated_data.pop("is_staff", None)
        validated_data.pop("is_superuser", None)
        password = validated_data.pop("password", None)
        user = User(**validated_data)
        if password is not None:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save()
        if groups is None:
            self._assign_role(user, role_value)
        else:
            user.groups.set(groups)
        return user

    @transaction.atomic
    def update(self, instance, validated_data):
        role_was_provided = "role" in validated_data
        role_value = validated_data.pop("role", None)
        groups = validated_data.pop("groups", None)
        validated_data.pop("is_staff", None)
        validated_data.pop("is_superuser", None)
        password = validated_data.pop("password", None)

        for field_name, value in validated_data.items():
            setattr(instance, field_name, value)

        if password not in (None, ""):
            instance.set_password(password)

        instance.save()
        if groups is not None:
            instance.groups.set(groups)
        elif role_was_provided:
            self._assign_role(instance, role_value)
        return instance
