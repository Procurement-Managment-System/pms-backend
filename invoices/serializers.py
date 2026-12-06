from decimal import Decimal

from django.core.exceptions import ValidationError as ModelValidationError
from rest_framework import serializers

from contracts.models import Contract
from core.payment_evidence import validate_evidence_file
from requisitions.models import PurchaseOrder

from .models import SupplierInvoice


class SupplierInvoiceCreateSerializer(serializers.Serializer):
    purchase_order = serializers.PrimaryKeyRelatedField(queryset=PurchaseOrder.objects.all(), required=False)
    contract = serializers.PrimaryKeyRelatedField(queryset=Contract.objects.all(), required=False)
    invoice_number = serializers.CharField(max_length=150)
    invoice_date = serializers.DateField()
    due_date = serializers.DateField(required=False, allow_null=True)
    currency = serializers.CharField(required=False, max_length=3)
    amount = serializers.DecimalField(max_digits=16, decimal_places=2, min_value=Decimal("0.01"))
    tax_amount = serializers.DecimalField(
        max_digits=16, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True,
    )
    document = serializers.FileField(max_length=255, allow_empty_file=False)

    def validate_document(self, value):
        return validate_evidence_file(value, label="Invoice document")

    def validate(self, attrs):
        if bool(attrs.get("purchase_order")) == bool(attrs.get("contract")):
            raise serializers.ValidationError("Select exactly one purchase order or contract.")
        invoice = SupplierInvoice(
            purchase_order=attrs.get("purchase_order"), contract=attrs.get("contract"), invoice_date=attrs["invoice_date"],
            due_date=attrs.get("due_date"), currency=attrs.get("currency", ""),
        )
        try:
            invoice.clean()
        except ModelValidationError as error:
            raise serializers.ValidationError(error.message_dict) from error
        return attrs


class SupplierInvoiceSerializer(serializers.ModelSerializer):
    po_number = serializers.CharField(source="purchase_order.reference", read_only=True)

    class Meta:
        model = SupplierInvoice
        fields = (
            "id", "number", "invoice_number", "purchase_order", "po_number", "contract",
            "requisition", "supplier", "invoice_date", "due_date", "currency",
            "amount", "tax_amount", "status", "match_status", "match_details",
            "decided_by", "decided_at", "decision_reason", "recorded_by", "created_at", "updated_at",
        )
        read_only_fields = fields


class InvoiceListFilterSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=SupplierInvoice.Status.choices, required=False)
    match_status = serializers.ChoiceField(choices=SupplierInvoice.MatchStatus.choices, required=False)
    supplier = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    po_number = serializers.RegexField(r"(?i)\APO-[0-9]+\Z", max_length=32, required=False)
    requisition_reference = serializers.RegexField(r"(?i)\AREQ-[0-9]+\Z", max_length=32, required=False)
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    q = serializers.CharField(required=False, allow_blank=True, max_length=255)

    def validate(self, attrs):
        start = attrs.get("date_from")
        end = attrs.get("date_to")
        if start and end and start > end:
            raise serializers.ValidationError({"date_to": "Use a date on or after the start date."})
        for field, prefix in (("po_number", "PO-"), ("requisition_reference", "REQ-")):
            if field in attrs:
                value = int(attrs[field][len(prefix):])
                if not 0 < value <= 2**63 - 1:
                    raise serializers.ValidationError({field: "Use a valid record reference."})
                attrs[field] = value
        return attrs


class InvoiceVerifySerializer(serializers.Serializer):
    override_reason = serializers.CharField(max_length=10000, allow_blank=True, default="")


class InvoiceReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=10000)


class InvoiceReadinessItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupplierInvoice
        fields = ("id", "number", "invoice_number", "amount", "status", "match_status")
        read_only_fields = fields


class PurchaseOrderPaymentReadinessSerializer(serializers.Serializer):
    ordered_total = serializers.CharField(read_only=True)
    received_value = serializers.CharField(read_only=True)
    invoiced_total_recorded = serializers.CharField(read_only=True)
    invoiced_total_verified = serializers.CharField(read_only=True)
    paid_total = serializers.CharField(read_only=True)
    remaining_payable = serializers.CharField(read_only=True)
    invoices = InvoiceReadinessItemSerializer(many=True, read_only=True)
    receiving_status = serializers.ChoiceField(choices=PurchaseOrder.ReceivingStatus.choices, read_only=True)
    valuation_warnings = serializers.ListField(child=serializers.CharField(), read_only=True)
