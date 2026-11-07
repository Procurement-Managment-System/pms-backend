"""Translate department/user objects to API JSON and validate incoming JSON.

Views decide what an HTTP request should do. Serializers define which input is
accepted, validate relationships and fields, save validated model data, and
shape model instances into the response fields the frontend receives.
"""

from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework import serializers

from .models import Campus, CostCenter, Department, DepartmentMembership

User = get_user_model()


class DepartmentHeadSerializer(serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "username", "first_name", "last_name", "full_name", "email"]

    def get_full_name(self, user) -> str:
        return user.get_full_name()


class DepartmentMembershipSerializer(serializers.ModelSerializer):
    user = DepartmentHeadSerializer(read_only=True)

    user_id = serializers.PrimaryKeyRelatedField(
        source="user",
        queryset=User.objects.filter(is_active=True),
        write_only=True,
    )

    department_name = serializers.CharField(
        source="department.name",
        read_only=True,
    )

    department_id = serializers.PrimaryKeyRelatedField(
        source="department",
        queryset=Department.objects.filter(is_active=True),
        write_only=True,
    )

    class Meta:
        model = DepartmentMembership
        fields = [
            "id",
            "user",
            "user_id",
            "department_name",
            "department_id",
            "is_active",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]

class DepartmentSerializer(serializers.ModelSerializer):
    campus_ids = serializers.PrimaryKeyRelatedField(
        source="campuses", queryset=Campus.objects.all(), many=True, required=False
    )
    head = DepartmentHeadSerializer(read_only=True)
    head_id = serializers.PrimaryKeyRelatedField(
        source="head",
        queryset=User.objects.filter(is_active=True),
        write_only=True,
        required=False,
        allow_null=True,
    )

    class Meta:
        model = Department
        fields = [
            "id",
            "name",
            "code",
            "campus",
            "campus_ids",
            "description",
            "head",
            "head_id",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_code(self, value):
        return value.strip().upper()

    def validate_name(self, value):
        return value.strip()

    def validate(self, attrs):
        if "campuses" in attrs:
            campuses = attrs["campuses"]
            if not campuses:
                raise serializers.ValidationError({"campus_ids": "Select at least one school."})
            names = {campus.name for campus in campuses}
            if (
                self.instance
                and self.instance.cost_centers.exclude(campus="")
                .exclude(campus__in=names).exists()
            ):
                raise serializers.ValidationError({
                    "campus_ids": "Reassign this department's cost centres before removing their school."
                })
            current = getattr(self.instance, "campus", "")
            attrs["campus"] = current if current in names else campuses[0].name
        elif "campus" in attrs and (
            not self.instance or attrs["campus"] != self.instance.campus
        ):
            # Keep legacy API clients working without creating school records.
            if (
                self.instance
                and self.instance.cost_centers.exclude(campus="")
                .exclude(campus=attrs["campus"]).exists()
            ):
                raise serializers.ValidationError({
                    "campus": "Reassign this department's cost centres before changing their school."
                })
            attrs["campuses"] = list(Campus.objects.filter(name=attrs["campus"]))
        return attrs


class DepartmentPageSerializer(serializers.Serializer):
    """Paginated response returned by the department list endpoint."""

    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = DepartmentSerializer(many=True)


class DepartmentHeadCandidatePageSerializer(serializers.Serializer):
    """Paginated response returned by the department-head picker endpoint."""

    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = DepartmentHeadSerializer(many=True)


class CampusSerializer(serializers.ModelSerializer):
    owner = DepartmentHeadSerializer(read_only=True)
    owner_id = serializers.PrimaryKeyRelatedField(
        source="owner",
        queryset=User.objects.filter(is_active=True),
        write_only=True,
        required=False,
        allow_null=True,
    )

    class Meta:
        model = Campus
        fields = [
            "id", "name", "code", "region", "owner", "owner_id",
            "address", "phone", "is_active", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_name(self, value):
        return value.strip()

    def validate_code(self, value):
        return value.strip().upper()

    @transaction.atomic
    def update(self, instance, validated_data):
        previous_name = instance.name
        instance = super().update(instance, validated_data)
        if instance.name != previous_name:
            Department.objects.filter(campus=previous_name).update(campus=instance.name)
            CostCenter.objects.filter(campus=previous_name).update(campus=instance.name)
        return instance


class CostCenterSerializer(serializers.ModelSerializer):
    department_name = serializers.CharField(source="department.name", read_only=True)
    department_id = serializers.PrimaryKeyRelatedField(
        source="department", queryset=Department.objects.all()
    )
    owner_name = serializers.SerializerMethodField()
    owner_id = serializers.PrimaryKeyRelatedField(
        source="owner",
        queryset=User.objects.filter(is_active=True),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = CostCenter
        fields = [
            "id", "name", "code", "department_name", "department_id",
            "campus", "owner_name", "owner_id", "is_active",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_owner_name(self, instance) -> str:
        if not instance.owner:
            return "Unassigned"
        return instance.owner.get_full_name() or instance.owner.get_username()

    def validate_name(self, value):
        return value.strip()

    def validate_code(self, value):
        return value.strip().upper()

    def validate(self, attrs):
        department = attrs.get("department", getattr(self.instance, "department", None))
        if not department:
            return attrs
        names = set(department.campuses.values_list("name", flat=True))
        if not names and department.campus:
            names.add(department.campus)
        campus = attrs.get("campus", getattr(self.instance, "campus", ""))
        if not campus and len(names) == 1:
            attrs["campus"] = next(iter(names))
        elif names and campus not in names:
            raise serializers.ValidationError({"campus": "Choose a school assigned to this department."})
        return attrs
