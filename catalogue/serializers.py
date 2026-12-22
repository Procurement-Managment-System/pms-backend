from rest_framework import serializers
from django.db.models import Q
from core.record_codes import AutomaticCodeMixin

from .models import CatalogueCategory, CatalogueItem
from .availability import validate_availability, replace_availability


class AvailabilityField(serializers.Field):
    def to_internal_value(self, data):
        return validate_availability(data)

    def to_representation(self, value):
        return [{'school': row.school_id, 'department': row.department_id} for row in value.all()]


class AvailabilityMixin:
    def create(self, validated_data):
        from django.db import transaction
        with transaction.atomic():
            assignments = validated_data.pop('availability', [])
            instance = super().create(validated_data)
            replace_availability(instance, assignments)
            return instance

    def update(self, instance, validated_data):
        from django.db import transaction
        with transaction.atomic():
            assignments = validated_data.pop('availability', None)
            instance = super().update(instance, validated_data)
            if assignments is not None:
                replace_availability(instance, assignments)
            return instance


class CatalogueItemSerializer(AutomaticCodeMixin, AvailabilityMixin, serializers.ModelSerializer):
    def validate_school_types(self, value):
        from .school_types import validate_school_types
        return validate_school_types(value)
    code_kind = "item"
    type_display = serializers.CharField(source="get_type_display", read_only=True)
    categories = serializers.SerializerMethodField()
    availability = AvailabilityField(required=False)
    request_count = serializers.IntegerField(read_only=True, default=0)
    requested_quantity = serializers.IntegerField(read_only=True, default=0)
    usage = serializers.SerializerMethodField()
    reviewer_category_name = serializers.CharField(source="reviewer_category.name", read_only=True, allow_null=True)

    def get_usage(self, obj):
        from .usage import HIGH_USAGE_REQUESTS
        return 'High' if getattr(obj, 'request_count', 0) >= HIGH_USAGE_REQUESTS else 'Low'

    def validate_unit(self, value):
        from .units import normalize_unit
        return normalize_unit(value)

    def get_categories(self, obj) -> list[str]:
        linked = list(obj.categories.all())
        has_linked = bool(linked)
        request = self.context.get('request')
        if request:
            from .availability import manages_catalogue, categories_for, organisation_pairs
            if not manages_catalogue(request):
                if 'visible_category_ids' not in self.context:
                    self.context['visible_category_ids'] = set(categories_for(organisation_pairs(request.user)).values_list('pk', flat=True))
                linked = [category for category in linked if category.pk in self.context['visible_category_ids']]
        if has_linked:
            return [category.name for category in linked if category.is_active]
        return [obj.category] if obj.category else []

    def to_representation(self, instance):
        data = super().to_representation(instance)
        category = getattr(instance, "category_record", None)
        if category and category.reviewer_category_id:
            data["reviewer_category"] = category.reviewer_category_id
            data["reviewer_category_name"] = category.reviewer_category.name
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
            "unit",
            "unit_price",
            "school_types",
            "availability",
            "request_count",
            "requested_quantity",
            "usage",
            "type",
            "type_display",
            "procurement_class",
            "classification_depends_on_use",
            "reviewer_category",
            "reviewer_category_name",
            "reviewer_category_label",
            "category",
            "categories",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "reviewer_category" in attrs and attrs["reviewer_category"] is not None:
            attrs["reviewer_category_label"] = ""
        return attrs

    def validate_name(self, value):
        from .identity import clean_name
        from core.procurement_policy import is_payroll
        name = clean_name(value)
        if is_payroll(name):
            raise serializers.ValidationError('Salaries and allowances are not procurement items.')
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
        from .identity import clean_name
        from core.procurement_policy import is_payroll
        if is_payroll(value):
            raise serializers.ValidationError('Payroll categories are not included.')
        return clean_name(value) if value else value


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
            "unit",
            "unit_price",
            "school_types",
            "availability",
            "request_count",
            "requested_quantity",
            "usage",
            "procurement_class",
            "classification_depends_on_use",
            "reviewer_category",
            "reviewer_category_name",
            "reviewer_category_label",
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


class CatalogueCategorySerializer(AutomaticCodeMixin, AvailabilityMixin, serializers.ModelSerializer):
    def validate_school_types(self, value):
        from .school_types import validate_school_types
        return validate_school_types(value)
    code_kind = "category"
    id = serializers.CharField(read_only=True)
    type = serializers.ChoiceField(choices=["Goods", "Services"])
    status = CategoryStatusField(source="is_active")
    itemCount = serializers.SerializerMethodField()
    availability = AvailabilityField(required=False)
    reviewer_category_name = serializers.CharField(
        source="reviewer_category.name", read_only=True, allow_null=True,
    )

    class Meta:
        model = CatalogueCategory
        fields = [
            "id", "name", "code", "type", "status", "description", "itemCount",
            "availability", "school_types", "reviewer_category", "reviewer_category_name",
        ]

    def validate_name(self, value):
        from .identity import clean_name
        from core.procurement_policy import is_payroll
        value = clean_name(value)
        if is_payroll(value):
            raise serializers.ValidationError('Payroll categories are not included.')
        matches = CatalogueCategory.objects.filter(name__iexact=value)
        if self.instance:
            matches = matches.exclude(pk=self.instance.pk)
        if not value or matches.exists():
            raise serializers.ValidationError(
                "Use a non-empty category name that is not already registered."
            )
        return value

    def validate_reviewer_category(self, value):
        if value and (
            not value.department.is_active
            or value.department.activation_pending
        ):
            raise serializers.ValidationError(
                "Choose a reviewer category in an active shared department."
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
