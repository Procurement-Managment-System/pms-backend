"""Translate department/user objects to API JSON and validate incoming JSON.

Views decide what an HTTP request should do. Serializers define which input is
accepted, validate relationships and fields, save validated model data, and
shape model instances into the response fields the frontend receives.
"""

from django.contrib.auth import get_user_model
from rest_framework import serializers

from .models import Campus, CostCenter, Department, ReviewerAssignment

User = get_user_model()


class DepartmentHeadSerializer(serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "username", "first_name", "last_name", "full_name", "email"]

    def get_full_name(self, user) -> str:
        return user.get_full_name()


class DepartmentSerializer(serializers.ModelSerializer):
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


class ReviewerAssignmentSerializer(serializers.ModelSerializer):
    user = serializers.PrimaryKeyRelatedField(queryset=User.objects.filter(is_active=True))
    department_name = serializers.CharField(source="department.name", read_only=True, default=None)

    class Meta:
        model = ReviewerAssignment
        fields = [
            "id", "user", "title", "school", "section", "department",
            "department_name", "request_type", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_title(self, value):
        title = value.strip()
        if not title:
            raise serializers.ValidationError("Enter the reviewer's assignment title.")
        return title

    def validate(self, attrs):
        user = attrs.get("user", getattr(self.instance, "user", None))
        school = attrs.get("school", getattr(self.instance, "school", None))
        section = attrs.get("section", getattr(self.instance, "section", None))
        department = attrs.get("department", getattr(self.instance, "department", None))
        request_type = attrs.get(
            "request_type", getattr(self.instance, "request_type", ReviewerAssignment.RequestType.ANY)
        )
        if user and not user.groups.filter(name__iexact="Reviewer").exists():
            raise serializers.ValidationError({"user": "Assign the Reviewer role before adding reviewer scopes."})
        if school is None and section is None and department is None and request_type == ReviewerAssignment.RequestType.ANY:
            raise serializers.ValidationError("Choose at least one school, section, department, or request type scope.")
        return attrs
