from rest_framework import serializers
from django.db.models import Q
from core.record_codes import AutomaticCodeMixin

from .models import CatalogueCategory, CatalogueItem


class CatalogueItemSerializer(AutomaticCodeMixin, serializers.ModelSerializer):
    code_kind = "item"
    type_display = serializers.CharField(source="get_type_display", read_only=True)
    categories = serializers.SerializerMethodField()

    def get_categories(self, obj) -> list[str]:
        linked = list(obj.categories.all())
        if linked:
            return [category.name for category in linked if category.is_active]
        return [obj.category] if obj.category else []

    def to_representation(self, instance):
        data = super().to_representation(instance)
        names = data.get('categories', [])
        if data.get('category') not in names:
            data['category'] = names[0] if names else ''
        return data

    class Meta:
        model = CatalogueItem
        fields = [
            "id",
            "name",
            "code",
            "description",
            "type",
            "type_display",
            "category",
            "categories",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_name(self, value):
        name = value.strip()
        if not name:
            raise serializers.ValidationError("Name cannot be blank.")
        matches = CatalogueItem.objects.filter(name__iexact=name)
        if self.instance is not None:
            matches = matches.exclude(pk=self.instance.pk)
        if matches.exists():
            raise serializers.ValidationError(
                "A catalogue item with this name already exists."
            )
        return name

    def validate_category(self, value):
        return value.strip() if value else value


class CatalogueItemPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = CatalogueItemSerializer(many=True)


class CatalogueItemErrorSerializer(serializers.Serializer):
    detail = serializers.CharField()


class FrontendCatalogueItemSerializer(CatalogueItemSerializer):
    id = serializers.CharField(read_only=True)
    type = serializers.ChoiceField(choices=["Goods", "Service"])
    status = serializers.ChoiceField(
        source="review_status",
        choices=[
            "Approved",
            "Submitted to Finance",
            "Under review",
            "Rejected",
        ],
    )
    rejectionReason = serializers.CharField(
        source="rejection_reason", required=False, allow_blank=True
    )

    class Meta(CatalogueItemSerializer.Meta):
        fields = [
            "id",
            "name",
            "description",
            "category",
            "categories",
            "type",
            "status",
            "code",
            "rejectionReason",
        ]
        read_only_fields = ["id"]

    def validate_type(self, value):
        return "goods" if value == "Goods" else "services"

    def validate_category(self, value):
        from .models import CatalogueCategory

        value = super().validate_category(value)
        if not CatalogueCategory.objects.filter(name=value, is_active=True).exists():
            raise serializers.ValidationError("Choose an active catalogue category.")
        return value

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["type"] = "Goods" if instance.type == "goods" else "Service"
        data["code"] = instance.code or f"CAT-{instance.pk:04d}"
        return data


class CategoryStatusField(serializers.ChoiceField):
    def __init__(self, **kwargs):
        super().__init__(choices=["Active", "Inactive"], **kwargs)

    def to_internal_value(self, data):
        return super().to_internal_value(data) == "Active"

    def to_representation(self, value):
        return "Active" if value else "Inactive"


class CatalogueCategorySerializer(AutomaticCodeMixin, serializers.ModelSerializer):
    code_kind = "category"
    id = serializers.CharField(read_only=True)
    type = serializers.ChoiceField(choices=["Goods", "Services"])
    status = CategoryStatusField(source="is_active")
    itemCount = serializers.SerializerMethodField()

    class Meta:
        model = CatalogueCategory
        fields = ["id", "name", "code", "type", "status", "description", "itemCount"]

    def validate_name(self, value):
        value = value.strip()
        matches = CatalogueCategory.objects.filter(name__iexact=value)
        if self.instance:
            matches = matches.exclude(pk=self.instance.pk)
        if not value or matches.exists():
            raise serializers.ValidationError(
                "Use a non-empty category name that is not already registered."
            )
        return value

    def get_itemCount(self, obj) -> int:
        if hasattr(obj, 'published_item_count'):
            return obj.published_item_count
        from .services import published_items

        return published_items().filter(Q(categories=obj) | Q(categories__isnull=True, category=obj.name)).distinct().count()

    def to_internal_value(self, data):
        values = super().to_internal_value(data)
        if "type" in values:
            values["type"] = values["type"].lower()
        return values

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["type"] = "Goods" if obj.type == "goods" else "Services"
        return data

    def update(self, instance, validated_data):
        from django.db import transaction

        with transaction.atomic():
            instance = CatalogueCategory.objects.select_for_update().get(pk=instance.pk)
            if (
                "type" in validated_data
                and CatalogueItem.objects.filter(Q(categories=instance) | Q(category__iexact=instance.name))
                .exclude(type=validated_data["type"])
                .exists()
            ):
                raise serializers.ValidationError(
                    {"type": "Reassign this category's items before changing its type."}
                )
            old_name = instance.name
            instance = super().update(instance, validated_data)
            if old_name != instance.name:
                CatalogueItem.objects.filter(category=old_name).update(
                    category=instance.name
                )
            return instance
