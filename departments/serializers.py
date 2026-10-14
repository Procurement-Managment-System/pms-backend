"""Translate department/user objects to API JSON and validate incoming JSON.

Views decide what an HTTP request should do. Serializers define which input is
accepted, validate relationships and fields, save validated model data, and
shape model instances into the response fields the frontend receives.
"""

from django.contrib.auth import get_user_model
from rest_framework import serializers

from .models import Department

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
