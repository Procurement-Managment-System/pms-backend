from rest_framework import serializers

from .models import CatalogueItem


class CatalogueItemSerializer(serializers.ModelSerializer):
    type_display = serializers.CharField(source="get_type_display", read_only=True)

    class Meta:
        model = CatalogueItem
        fields = [
            "id",
            "name",
            "description",
            "type",
            "type_display",
            "category",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class CatalogueItemPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = CatalogueItemSerializer(many=True)


class CatalogueItemErrorSerializer(serializers.Serializer):
    detail = serializers.CharField()
