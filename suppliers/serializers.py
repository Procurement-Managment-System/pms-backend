import re

from catalogue.models import CatalogueCategory
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.contrib.auth import get_user_model
from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field
from requisitions.serializers import MAX_ATTACHMENT_SIZE, ALLOWED_ATTACHMENT_EXTENSIONS

from .models import Supplier, SupplierAccount, SupplierDocument, SupplierFollowUp

User = get_user_model()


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
            "invalid_choice": (
                "Must be one of: PENDING, REJECTED, ACTIVE, INACTIVE, SUSPENDED."
            )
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
            "business_type",
            "website",
            "country",
            "city",
            "postal_code",
            "contact_person",
            "email",
            "phone",
            "address",
            "status",
            "suspension_reason",
            "rejection_reason",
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


class SupplierRejectSerializer(serializers.Serializer):
    reason = serializers.CharField(required=True, allow_blank=False, trim_whitespace=True, max_length=2000)


class SupplierAccountLinkRequestSerializer(serializers.Serializer):
    user_id = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())
    is_primary = serializers.BooleanField(required=False, default=False)


class SupplierAccountSerializer(serializers.ModelSerializer):
    user_id = serializers.IntegerField(read_only=True)
    supplier_id = serializers.IntegerField(read_only=True)

    class Meta:
        model = SupplierAccount
        fields = ["id", "user_id", "supplier_id", "is_primary", "created_at"]
        read_only_fields = fields


class SupplierDocumentUploadSerializer(serializers.ModelSerializer):
    effective_status = serializers.CharField(read_only=True)
    class Meta:
        model = SupplierDocument
        fields = [
            "id",
            "document_type",
            "file",
            "original_name",
            "expiry_date",
            "status",
            "effective_status",
            "uploaded_at",
        ]
        read_only_fields = ["id", "original_name", "status", "effective_status", "uploaded_at"]

    def validate_file(self, value):
        if not value.name.lower().endswith(ALLOWED_ATTACHMENT_EXTENSIONS):
            raise serializers.ValidationError("This file type is not allowed.")
        if value.size > MAX_ATTACHMENT_SIZE:
            raise serializers.ValidationError("Files can be at most 5 MB.")
        return value


class SupplierDocumentSerializer(serializers.ModelSerializer):
    effective_status = serializers.CharField(read_only=True)

    class Meta:
        model = SupplierDocument
        fields = [
            "id",
            "document_type",
            "original_name",
            "expiry_date",
            "status",
            "effective_status",
            "uploaded_at",
            "reviewed_at",
            "review_comment",
        ]
        read_only_fields = fields


class SupplierDocumentReviewSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["verify", "reject"])
    comment = serializers.CharField(required=False, allow_blank=True, max_length=2000)

    def validate(self, attrs):
        if attrs["action"] == "reject" and not attrs.get("comment", "").strip():
            raise serializers.ValidationError({"comment": "A rejection comment is required."})
        return attrs


class SupplierProfileSerializer(SupplierSerializer):
    status = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    registration_number = serializers.CharField(read_only=True)
    tax_id = serializers.CharField(read_only=True)
    categories = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=CatalogueCategory.objects.all(),
        required=False,
    )

    class Meta(SupplierSerializer.Meta):
        fields = [
            "id",
            "name",
            "registration_number",
            "tax_id",
            "business_type",
            "website",
            "country",
            "city",
            "postal_code",
            "incorporation_date",
            "categories",
            "contact_person",
            "email",
            "phone",
            "address",
            "status",
            "rejection_reason",
            "suspension_reason",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "name",
            "registration_number",
            "tax_id",
            "status",
            "created_at",
            "updated_at",
        ]


class SupplierRegistrationSerializer(SupplierSerializer):
    contact_person = serializers.CharField(max_length=255)
    phone = serializers.CharField(max_length=32)
    password = serializers.CharField(
        write_only=True, trim_whitespace=False, style={"input_type": "password"}
    )
    password_confirm = serializers.CharField(
        write_only=True, trim_whitespace=False, style={"input_type": "password"}
    )

    class Meta(SupplierSerializer.Meta):
        fields = [
            "name",
            "registration_number",
            "tax_id",
            "business_type",
            "website",
            "country",
            "city",
            "postal_code",
            "contact_person",
            "email",
            "phone",
            "address",
            "password",
            "password_confirm",
        ]
        read_only_fields = []

    def validate(self, attrs):
        if attrs["password"] != attrs["password_confirm"]:
            raise serializers.ValidationError(
                {"password_confirm": "Passwords do not match."}
            )
        if User.objects.filter(email__iexact=attrs["email"]).exists():
            raise serializers.ValidationError(
                {"email": "An account with this email already exists."}
            )
        candidate = User(
            username=attrs["email"][: User._meta.get_field("username").max_length],
            email=attrs["email"],
            first_name=attrs["contact_person"].split(" ", 1)[0],
        )
        try:
            validate_password(attrs["password"], user=candidate)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": exc.messages}) from exc
        return attrs


class SupplierInvitationTokenSerializer(serializers.Serializer):
    invitation_token = serializers.CharField(max_length=128, write_only=True)

    def get_fields(self):
        fields = super().get_fields()
        fields["invitation_token"].required = settings.SUPPLIER_REGISTRATION_INVITATION_REQUIRED
        return fields


class SupplierOnboardingRequestSerializer(SupplierInvitationTokenSerializer):
    """Request an email verification code before supplier registration."""

    email = serializers.EmailField()

    def validate_email(self, value):
        email = value.strip().lower()
        if (
            Supplier.objects.filter(email__iexact=email).exists()
            or User.objects.filter(email__iexact=email).exists()
        ):
            raise serializers.ValidationError(
                "An account with this email already exists."
            )
        return email


class SupplierOnboardingVerifySerializer(SupplierInvitationTokenSerializer, SupplierRegistrationSerializer):
    """Complete supplier registration by confirming the emailed code."""

    code = serializers.RegexField(
        r"^\d{6}$",
        error_messages={"invalid": "Enter the 6-digit verification code."},
    )

    class Meta(SupplierRegistrationSerializer.Meta):
        fields = SupplierRegistrationSerializer.Meta.fields + ["code", "invitation_token"]


class SupplierPortalAccessField(serializers.ChoiceField):
    labels = {
        "PENDING": "Pending",
        "REJECTED": "Rejected",
        "ACTIVE": "Active",
        "SUSPENDED": "Suspended",
        "INACTIVE": "Inactive",
    }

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
    businessType = serializers.CharField(
        source="business_type", required=False, allow_blank=True
    )
    website = serializers.URLField(required=False, allow_blank=True)
    country = serializers.CharField(required=False, allow_blank=True)
    city = serializers.CharField(required=False, allow_blank=True)
    postalCode = serializers.CharField(
        source="postal_code", required=False, allow_blank=True
    )
    portalAccess = SupplierPortalAccessField(source="status", required=False)
    category = serializers.CharField(read_only=True, default="")
    qualification = serializers.CharField(read_only=True, default="Not recorded")
    documents = serializers.SerializerMethodField()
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
            "businessType",
            "website",
            "country",
            "city",
            "postalCode",
            "documents",
            "suspensionReason",
        ]
        read_only_fields = ["id"]

    def validate_contact(self, value):
        return super().validate_email(value)

    def validate_registration(self, value):
        return super().validate_registration_number(value)

    @extend_schema_field(serializers.ListField)
    def get_documents(self, instance):
        return [
            {
                "id": document.pk,
                "name": document.original_name,
                "type": document.document_type,
                "status": document.effective_status,
            }
            for document in instance.documents.all()
        ]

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


class SupplierPasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class SupplierPasswordResetConfirmSerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.RegexField(r"^\d{6}$", error_messages={"invalid": "Enter the 6-digit code from the email."})
    password = serializers.CharField(write_only=True, trim_whitespace=False)
    password_confirm = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate(self, attrs):
        if attrs["password"] != attrs["password_confirm"]:
            raise serializers.ValidationError({"password_confirm": "Passwords do not match."})
        return attrs
