from django.db import transaction
from rest_framework import serializers

from .models import Requisition, RequisitionItem


class RequisitionItemSerializer(serializers.ModelSerializer):
    catalogue_item_name = serializers.CharField(
        source="catalogue_item.name", read_only=True
    )

    class Meta:
        model = RequisitionItem
        fields = ["id", "catalogue_item", "catalogue_item_name", "quantity", "notes"]

    def validate_catalogue_item(self, item):
        if not item.is_active:
            raise serializers.ValidationError("This catalogue item is not active.")
        return item

    def validate_quantity(self, value):
        if value < 1:
            raise serializers.ValidationError("Quantity must be at least 1.")
        return value


class RequisitionSerializer(serializers.ModelSerializer):
    items = RequisitionItemSerializer(many=True)
    requester = serializers.PrimaryKeyRelatedField(read_only=True)
    department_name = serializers.CharField(
        source="department.name", read_only=True
    )
    request_type_display = serializers.CharField(
        source="get_request_type_display", read_only=True
    )
    status_display = serializers.CharField(
        source="get_status_display", read_only=True
    )
    current_level_name = serializers.CharField(
        source="current_level.name", read_only=True, default=None
    )
    workflow_route_name = serializers.CharField(
        source="workflow_route.name", read_only=True, default=None
    )

    class Meta:
        model = Requisition
        fields = [
            "id",
            "requester",
            "title",
            "department",
            "department_name",
            "request_type",
            "request_type_display",
            "status",
            "status_display",
            "is_emergency",
            "emergency_justification",
            "current_level",
            "current_level_name",
            "workflow_route",
            "workflow_route_name",
            "items",
            "submitted_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "requester",
            "status",
            "current_level",
            "workflow_route",
            "submitted_at",
            "created_at",
            "updated_at",
        ]

    def validate_title(self, value):
        title = value.strip()
        if not title:
            raise serializers.ValidationError("Title cannot be blank.")
        return title

    def validate_items(self, items):
        # Requisitions are made of items; an empty basket is not submittable.
        if not items:
            raise serializers.ValidationError("Add at least one item.")
        return items

    def validate(self, attrs):
        # Emergency requests must explain why.
        is_emergency = attrs.get(
            "is_emergency", getattr(self.instance, "is_emergency", False)
        )
        justification = attrs.get(
            "emergency_justification",
            getattr(self.instance, "emergency_justification", ""),
        )
        if is_emergency and not (justification or "").strip():
            raise serializers.ValidationError(
                {
                    "emergency_justification": (
                        "A justification is required for an emergency request."
                    )
                }
            )
        attrs["emergency_justification"] = (justification or "").strip()

        # The request type is fixed once the requisition exists.
        if (
            self.instance is not None
            and "request_type" in attrs
            and attrs["request_type"] != self.instance.request_type
        ):
            raise serializers.ValidationError(
                {"request_type": "The request type cannot be changed after creation."}
            )

        # Goods requisitions take goods items, services take services items.
        request_type = attrs.get("request_type") or (
            self.instance.request_type if self.instance else None
        )
        for item in attrs.get("items", []):
            if item["catalogue_item"].type != request_type:
                raise serializers.ValidationError(
                    {
                        "items": (
                            f"'{item['catalogue_item'].name}' is not a "
                            f"{request_type} item."
                        )
                    }
                )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        items = validated_data.pop("items")
        requisition = Requisition.objects.create(**validated_data)
        RequisitionItem.objects.bulk_create(
            [RequisitionItem(requisition=requisition, **item) for item in items]
        )
        return requisition

    @transaction.atomic
    def update(self, instance, validated_data):
        items = validated_data.pop("items", None)
        instance = super().update(instance, validated_data)
        if items is not None:
            instance.items.all().delete()
            RequisitionItem.objects.bulk_create(
                [
                    RequisitionItem(requisition=instance, **item)
                    for item in items
                ]
            )
        return instance


class RequisitionPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = RequisitionSerializer(many=True)


class RequisitionRejectSerializer(serializers.Serializer):
    reason = serializers.CharField()


class RequisitionErrorSerializer(serializers.Serializer):
    detail = serializers.CharField()
