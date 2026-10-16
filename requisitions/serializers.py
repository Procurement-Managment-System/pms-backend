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

    class Meta:
        model = Requisition
        fields = [
            "id", "title", "request_type", "status",
            "requester", "items", "created_at", "updated_at",
        ]
        read_only_fields = ["status", "requester", "created_at", "updated_at"]

    def validate_items(self, items):
        if not items:
            raise serializers.ValidationError("Add at least one item.")
        return items

    def validate(self, attrs):
        if (
            self.instance is not None
            and "request_type" in attrs
            and attrs["request_type"] != self.instance.request_type
        ):
            raise serializers.ValidationError(
                {"request_type": "The request type cannot be changed after creation."}
            )

        request_type = attrs.get("request_type") or (
            self.instance.request_type if self.instance else None
        )
        for item in attrs.get("items", []):
            if item["catalogue_item"].type != request_type:
                raise serializers.ValidationError(
                    {"items": f"'{item['catalogue_item'].name}' is not a {request_type} item."}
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
                [RequisitionItem(requisition=instance, **item) for item in items]
            )
        return instance