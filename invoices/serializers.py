from decimal import Decimal

from django.core.exceptions import ValidationError as ModelValidationError
from rest_framework import serializers

from core.payment_evidence import validate_evidence_file
from requisitions.models import PurchaseOrder

from .models import SupplierInvoice


class SupplierInvoiceCreateSerializer(serializers.Serializer):
    purchase_order = serializers.PrimaryKeyRelatedField(queryset=PurchaseOrder.objects.all())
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
        invoice = SupplierInvoice(
            purchase_order=attrs["purchase_order"], invoice_date=attrs["invoice_date"],
            due_date=attrs.get("due_date"), currency=attrs.get("currency", ""),
        )
        try:
            invoice.clean()
        except ModelValidationError as error:
            raise serializers.ValidationError(error.message_dict) from error
        return attrs
