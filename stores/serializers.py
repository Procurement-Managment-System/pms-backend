from rest_framework import serializers

from requisitions.models import PurchaseOrder

from .models import GoodsReceipt, GoodsReceiptLine
from .services import next_grn_number, receipt_line_values


class PurchaseOrderLineKeySerializer(serializers.Serializer):
    requisition_item = serializers.IntegerField(min_value=1, max_value=2**63 - 1)

    def validate(self, attrs):
        if "requisition_item" not in attrs:
            raise serializers.ValidationError({"requisition_item": "This field is required."})
        return attrs


class PurchaseOrderProgressLineSerializer(serializers.Serializer):
    po_line_key = PurchaseOrderLineKeySerializer()
    item_name = serializers.CharField()
    unit = serializers.CharField()
    ordered_qty = serializers.IntegerField()
    received_qty = serializers.IntegerField()
    outstanding_qty = serializers.IntegerField()
    raw_outstanding_qty = serializers.IntegerField()


class StorePurchaseOrderSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    number = serializers.CharField(source="reference")
    supplier = serializers.IntegerField(source="supplier_id")
    supplier_name = serializers.CharField()
    department = serializers.CharField(source="department_name")
    expected_delivery_date = serializers.DateField(allow_null=True)
    status = serializers.CharField()
    outstanding_qty = serializers.IntegerField()


class StorePurchaseOrderDetailSerializer(StorePurchaseOrderSerializer):
    requisition = serializers.IntegerField(source="requisition_id")
    lines = PurchaseOrderProgressLineSerializer(many=True)


class GoodsReceiptLineSerializer(serializers.ModelSerializer):
    po_line_key = PurchaseOrderLineKeySerializer()
    over_delivery_qty = serializers.IntegerField(read_only=True)
    over_delivery = serializers.SerializerMethodField()
    outstanding_qty = serializers.SerializerMethodField()

    class Meta:
        model = GoodsReceiptLine
        fields = [
            "id", "po_line_key", "catalogue_item", "item_name", "unit", "ordered_qty",
            "previously_received_qty", "received_qty", "accepted_qty", "rejected_qty",
            "notes", "outstanding_qty", "over_delivery", "over_delivery_qty",
        ]

    def get_over_delivery(self, line) -> bool:
        return line.over_delivery_qty > 0

    def get_outstanding_qty(self, line) -> int:
        return max(line.ordered_qty - line.previously_received_qty - line.received_qty, 0)


class GoodsReceiptSerializer(serializers.ModelSerializer):
    purchase_order_number = serializers.CharField(source="purchase_order.reference", read_only=True)
    supplier = serializers.IntegerField(source="purchase_order.supplier_id", read_only=True)
    supplier_name = serializers.CharField(source="purchase_order.supplier_name", read_only=True)
    lines = GoodsReceiptLineSerializer(many=True, read_only=True)

    class Meta:
        model = GoodsReceipt
        fields = [
            "id", "number", "purchase_order", "purchase_order_number", "supplier", "supplier_name",
            "delivery_type", "status", "received_by", "received_at", "notes", "verified_by",
            "verified_at", "created_at", "updated_at", "lines",
        ]
        read_only_fields = fields


class GoodsReceiptLineInputSerializer(serializers.Serializer):
    po_line_key = PurchaseOrderLineKeySerializer()
    received_qty = serializers.IntegerField(min_value=0, max_value=2**63 - 1)
    accepted_qty = serializers.IntegerField(min_value=0, max_value=2**63 - 1)
    rejected_qty = serializers.IntegerField(min_value=0, max_value=2**63 - 1)
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        # PATCH allows omitted receipt fields, but each supplied replacement line is complete.
        missing = {
            key: "This field is required."
            for key in ("po_line_key", "received_qty", "accepted_qty", "rejected_qty")
            if key not in attrs
        }
        if missing:
            raise serializers.ValidationError(missing)
        return attrs


class GoodsReceiptWriteSerializer(serializers.ModelSerializer):
    lines = GoodsReceiptLineInputSerializer(many=True, allow_empty=False)

    class Meta:
        model = GoodsReceipt
        fields = ["purchase_order", "delivery_type", "received_at", "notes", "lines"]

    def validate(self, attrs):
        order = attrs.get("purchase_order")
        if self.instance:
            if order and order.pk != self.instance.purchase_order_id:
                raise serializers.ValidationError({"purchase_order": "The purchase order cannot be changed."})
            order = self.instance.purchase_order
        order = PurchaseOrder.objects.select_for_update().get(pk=order.pk)

        delivery_type = attrs.get("delivery_type")
        lines = attrs.get("lines")
        if self.instance:
            if delivery_type is None:
                delivery_type = self.instance.delivery_type
            if lines is None:
                lines = list(self.instance.lines.values(
                    "po_line_key", "received_qty", "accepted_qty", "rejected_qty", "notes",
                ))
        attrs["purchase_order"] = order
        attrs["lines"] = receipt_line_values(order, delivery_type, lines)
        return attrs

    def create(self, validated_data):
        lines = validated_data.pop("lines")
        receipt = GoodsReceipt.objects.create(number=next_grn_number(), **validated_data)
        GoodsReceiptLine.objects.bulk_create(GoodsReceiptLine(receipt=receipt, **line) for line in lines)
        return receipt

    def update(self, instance, validated_data):
        lines = validated_data.pop("lines")
        receipt = super().update(instance, validated_data)
        existing = {line.po_line_key["requisition_item"]: line.pk for line in receipt.lines.all()}
        for line in lines:
            item_id = line["po_line_key"]["requisition_item"]
            line_id = existing.pop(item_id, None)
            if line_id is None:
                receipt.lines.create(**line)
            else:
                receipt.lines.filter(pk=line_id).update(**line)
        if existing:
            receipt.lines.filter(pk__in=existing.values()).delete()
        return receipt


class GoodsReceiptFilterSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=GoodsReceipt.Status.choices, required=False)
    po_number = serializers.CharField(required=False)
    supplier = serializers.IntegerField(min_value=1, required=False)
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    search = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        start, end = attrs.get("date_from"), attrs.get("date_to")
        if start and end and start > end:
            raise serializers.ValidationError({"date_to": "The end date must be on or after the start date."})
        return attrs
