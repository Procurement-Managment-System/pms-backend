from decimal import Decimal

from rest_framework import serializers
from catalogue.models import CatalogueItem

from .models import StockIssue, StockIssueLine, StockItem, StockMovement
from .stock import MAX_QUANTITY


class StockItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = StockItem
        fields = "__all__"


class StockReorderSerializer(serializers.ModelSerializer):
    reorder_level = serializers.IntegerField(min_value=0, max_value=MAX_QUANTITY, allow_null=True)

    class Meta:
        model = StockItem
        fields = ["reorder_level"]


class StockMovementSerializer(serializers.ModelSerializer):
    class Meta:
        model = StockMovement
        fields = "__all__"


class StockIssueLineSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source="stock_item.item_name", read_only=True)
    unit = serializers.CharField(source="stock_item.unit", read_only=True)

    class Meta:
        model = StockIssueLine
        fields = ["id", "stock_item", "item_name", "unit", "quantity", "unit_cost", "line_value"]


class StockIssueSerializer(serializers.ModelSerializer):
    lines = StockIssueLineSerializer(many=True, read_only=True)

    class Meta:
        model = StockIssue
        fields = ["id", "number", "department", "cost_center", "requisition", "issued_by", "issued_at",
                  "notes", "created_at", "lines"]
        read_only_fields = fields


class StockIssueLineInputSerializer(serializers.Serializer):
    stock_item = serializers.IntegerField(min_value=1, max_value=MAX_QUANTITY)
    quantity = serializers.IntegerField(min_value=1, max_value=MAX_QUANTITY)


class StockIssueCreateSerializer(serializers.ModelSerializer):
    lines = StockIssueLineInputSerializer(many=True, allow_empty=False)

    class Meta:
        model = StockIssue
        fields = ["department", "cost_center", "requisition", "notes", "lines"]

    def validate(self, attrs):
        center = attrs.get("cost_center")
        if center and center.department_id != attrs["department"].pk:
            raise serializers.ValidationError({"cost_center": "The cost center must belong to the selected department."})
        return attrs


class StockFilterSerializer(serializers.Serializer):
    low_stock = serializers.BooleanField(required=False)
    q = serializers.CharField(required=False, allow_blank=True)
    catalogue_item = serializers.IntegerField(min_value=1, max_value=MAX_QUANTITY, required=False)


class BusinessDateRangeSerializer(serializers.Serializer):
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)

    def validate(self, attrs):
        start, end = attrs.get("date_from"), attrs.get("date_to")
        if start and end and start > end:
            raise serializers.ValidationError({"date_to": "The end date must be on or after the start date."})
        return attrs


class StockMovementFilterSerializer(BusinessDateRangeSerializer):
    movement_type = serializers.ChoiceField(choices=StockMovement.Type.choices, required=False)


class StockIssueFilterSerializer(BusinessDateRangeSerializer):
    department = serializers.IntegerField(min_value=1, max_value=MAX_QUANTITY, required=False)
    stock_item = serializers.IntegerField(min_value=1, max_value=MAX_QUANTITY, required=False)


class StockAdjustmentSerializer(serializers.Serializer):
    stock_item = serializers.PrimaryKeyRelatedField(queryset=StockItem.objects.all(), required=False)
    catalogue_item = serializers.PrimaryKeyRelatedField(queryset=CatalogueItem.objects.all(), required=False)
    item_name = serializers.CharField(max_length=255, required=False)
    unit = serializers.CharField(max_length=50, required=False)
    quantity_delta = serializers.IntegerField(min_value=-MAX_QUANTITY, max_value=MAX_QUANTITY)
    reason = serializers.CharField()
    unit_cost = serializers.DecimalField(max_digits=16, decimal_places=2, min_value=Decimal(0), required=False)

    def validate(self, attrs):
        delta = attrs["quantity_delta"]
        if not delta:
            raise serializers.ValidationError({"quantity_delta": "The adjustment cannot be zero."})
        if delta > 0 and "unit_cost" not in attrs:
            raise serializers.ValidationError({"unit_cost": "A positive adjustment requires a unit cost."})
        if "stock_item" in attrs:
            if any(field in attrs for field in ("catalogue_item", "item_name", "unit")):
                raise serializers.ValidationError({"stock_item": "Supply either a stock item or an item identity."})
        elif delta < 0:
            raise serializers.ValidationError({"stock_item": "A negative adjustment requires an existing stock item."})
        elif "catalogue_item" in attrs:
            if "item_name" in attrs or "unit" in attrs:
                raise serializers.ValidationError({"catalogue_item": "Catalogue items provide their own name and unit."})
        elif not {"item_name", "unit"} <= attrs.keys():
            raise serializers.ValidationError({"item_name": "Supply a catalogue item, or both item_name and unit."})
        return attrs
