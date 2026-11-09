import re

from rest_framework import serializers

from .models import Supplier, SupplierFollowUp


class SupplierSerializer(serializers.ModelSerializer):
    registration_number = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=100,
        validators=[],
    )
    status = serializers.ChoiceField(
        choices=Supplier.Status.choices,
        required=False,
        default=Supplier.Status.ACTIVE,
        error_messages={
            "invalid_choice": "Must be one of: ACTIVE, INACTIVE, SUSPENDED."
        },
    )
    updated_by = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = Supplier
        fields = [
            "id",
            "name",
            "registration_number",
            "tax_id",
            "contact_person",
            "email",
            "phone",
            "address",
            "status",
            "created_at",
            "updated_at",
            "updated_by",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "updated_by"]

    def validate_name(self, value):
        name = value.strip()
        matches = Supplier.objects.filter(name__iexact=name)
        if self.instance is not None:
            matches = matches.exclude(pk=self.instance.pk)
        if matches.exists():
            raise serializers.ValidationError(
                "A supplier with this name already exists."
            )
        return name

    def validate_registration_number(self, value):
        if value is None:
            return None
        registration_number = value.strip()
        if not registration_number:
            return None
        matches = Supplier.objects.filter(registration_number=registration_number)
        if self.instance is not None:
            matches = matches.exclude(pk=self.instance.pk)
        if matches.exists():
            raise serializers.ValidationError(
                "A supplier with this registration number already exists."
            )
        return registration_number

    def validate_email(self, value):
        return value.strip().lower()

    def validate_phone(self, value):
        phone = value.strip()
        if not phone:
            return phone
        if re.fullmatch(r"\+?[0-9 -]+", phone) is None:
            raise serializers.ValidationError(
                "Use digits with an optional leading +, spaces, and hyphens only."
            )
        digit_count = sum(character.isdigit() for character in phone)
        if not 7 <= digit_count <= 15:
            raise serializers.ValidationError(
                "Phone number must contain between 7 and 15 digits."
            )
        return phone


class SupplierPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = SupplierSerializer(many=True)


class SupplierErrorSerializer(serializers.Serializer):
    detail = serializers.CharField()


class SupplierPortalAccessField(serializers.ChoiceField):
    labels = {"ACTIVE": "Active", "SUSPENDED": "Suspended", "INACTIVE": "Inactive"}

    def __init__(self, **kwargs):
        super().__init__(choices=list(self.labels.values()), **kwargs)

    def to_internal_value(self, data):
        label = super().to_internal_value(data)
        return next(value for value, text in self.labels.items() if text == label)

    def to_representation(self, value):
        return self.labels[value]


class FrontendSupplierSerializer(SupplierSerializer):
    id = serializers.CharField(read_only=True)
    code = serializers.CharField(
        source="registration_number", read_only=True, allow_null=True
    )
    location = serializers.CharField(source="address", required=False, allow_blank=True)
    contact = serializers.EmailField(source="email", required=False)
    contactPerson = serializers.CharField(
        source="contact_person", required=False, allow_blank=True
    )
    registration = serializers.CharField(
        source="registration_number", required=False, allow_blank=True, allow_null=True
    )
    taxId = serializers.CharField(source="tax_id", required=False, allow_blank=True)
    portalAccess = SupplierPortalAccessField(source="status", required=False)
    category = serializers.CharField(read_only=True, default="")
    qualification = serializers.CharField(read_only=True, default="Not recorded")
    documents = serializers.ListField(read_only=True, default=list)
    suspensionReason = serializers.CharField(
        source="suspension_reason", required=False, allow_blank=True
    )

    class Meta(SupplierSerializer.Meta):
        fields = [
            "id",
            "name",
            "code",
            "location",
            "category",
            "contact",
            "qualification",
            "portalAccess",
            "contactPerson",
            "phone",
            "registration",
            "taxId",
            "documents",
            "suspensionReason",
        ]
        read_only_fields = ["id"]

    def validate_contact(self, value):
        return super().validate_email(value)

    def validate_registration(self, value):
        return super().validate_registration_number(value)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["code"] = instance.registration_number or f"SUP-{instance.pk:04d}"
        return data


class SupplierFollowUpSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    added_by = serializers.SerializerMethodField()
    edited_by = serializers.SerializerMethodField()

    class Meta:
        model = SupplierFollowUp
        fields = [
            "id",
            "supplier",
            "supplier_name",
            "action",
            "due_date",
            "status",
            "notes",
            "added_by",
            "edited_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "added_by", "edited_by", "created_at", "updated_at"]

    def get_added_by(self, obj) -> str:
        return obj.created_by.get_full_name() or obj.created_by.get_username()

    def get_edited_by(self, obj) -> str:
        return obj.updated_by.get_full_name() or obj.updated_by.get_username()

    def validate(self, data):
        if (
            self.instance
            and data.get("supplier", self.instance.supplier) != self.instance.supplier
        ):
            raise serializers.ValidationError(
                {"supplier": "A follow-up cannot be moved to another supplier."}
            )
        state = data.get("status", self.instance.status if self.instance else "OPEN")
        notes = data.get("notes", self.instance.notes if self.instance else "")
        if state == "RESOLVED" and not notes.strip():
            raise serializers.ValidationError(
                {"notes": "Record how the issue was resolved."}
            )
        return data
