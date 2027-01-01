from pathlib import Path
from rest_framework import serializers
from .models import (
    Contract,
    ContractChange,
    ContractDocument,
    ContractEvent,
    ContractMilestone,
    ServiceEvidence,
)


def person(user):
    return (user.get_full_name() or user.get_username()) if user else "Not recorded"


def validate_document(value):
    if value.size > 10 * 1024 * 1024:
        raise serializers.ValidationError("Use a file smaller than 10 MB.")
    if Path(value.name).suffix.lower() not in {
        ".pdf",
        ".txt",
        ".docx",
        ".xlsx",
        ".csv",
        ".png",
        ".jpg",
        ".jpeg",
    }:
        raise serializers.ValidationError("Upload PDF, Word, Excel, CSV or an image.")
    return value


from requisitions.work_activity import RecordActivityMixin


class ContractSerializer(RecordActivityMixin, serializers.ModelSerializer):
    pending_changes = serializers.IntegerField(read_only=True, default=0)
    pending_evidence = serializers.IntegerField(read_only=True, default=0)
    notice_days = serializers.IntegerField(min_value=1, max_value=365, default=30)
    reference = serializers.CharField(read_only=True)
    display_status = serializers.CharField(read_only=True)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    department_name = serializers.CharField(source="department.name", read_only=True, default=None)
    added_by = serializers.SerializerMethodField()
    contract_officer_name = serializers.SerializerMethodField()

    class Meta:
        model = Contract
        fields = [
            "work_activity",
            "id",
            "reference",
            "requisition",
            "award",
            "winning_quote",
            "service_lines",
            "title",
            "supplier",
            "supplier_name",
            "department",
            "department_name",
            "kind",
            "value",
            "currency",
            "start_date",
            "end_date",
            "notice_days",
            "description",
            "obligations",
            "status",
            "display_status",
            "added_by",
            "contract_officer",
            "contract_officer_name",
            "supplier_acknowledged_at",
            "supplier_acknowledgement_note",
            "created_at",
            "updated_at",
            "pending_changes",
            "pending_evidence",
        ]
        read_only_fields = ["status", "supplier_acknowledged_at", "supplier_acknowledgement_note", "award", "winning_quote", "service_lines", "created_at", "updated_at"]

    def get_added_by(self, obj):
        return person(obj.created_by)

    def get_contract_officer_name(self, obj):
        return person(obj.contract_officer) if obj.contract_officer_id else None

    def validate_contract_officer(self, user):
        from shared_auth.grants import is_supplier_account
        from core.permissions import is_store_manager

        if user is not None and (not user.is_active or is_supplier_account(user) or is_store_manager(user)):
            raise serializers.ValidationError("Choose an active GreenHill staff member as the contract officer.")
        return user

    def validate(self, attrs):
        start = attrs.get("start_date", getattr(self.instance, "start_date", None))
        end = attrs.get("end_date", getattr(self.instance, "end_date", None))
        if start and end and end < start:
            raise serializers.ValidationError(
                {"end_date": "End date must be on or after start date."}
            )
        if attrs.get("value", 1) <= 0:
            raise serializers.ValidationError(
                {"value": "Enter a value greater than zero."}
            )
        if "currency" in attrs and attrs["currency"] != "UGX":
            raise serializers.ValidationError(
                {"currency": "Contracts are currently recorded in UGX."}
            )
        requisition = attrs.get("requisition", getattr(self.instance, "requisition", None))
        department = attrs.get('department', getattr(self.instance, 'department', None))
        if department is None and not (requisition and requisition.fulfilment_group_id):
            raise serializers.ValidationError({'department': 'Select the responsible department.'})
        if self.instance and "requisition" in attrs and requisition != self.instance.requisition:
            raise serializers.ValidationError({"requisition": "The linked requisition cannot be changed."})
        if requisition:
            self.validate_service_requisition(attrs, requisition)
        return attrs


    def validate_service_requisition(self, attrs, requisition):
        from requisitions.catalogue_workflow import validate_fulfilment
        from requisitions.models import Award
        from requisitions.orders import chosen_document
        chosen = chosen_document(requisition)
        if chosen == Award.NextDocument.PURCHASE_ORDER:
            raise serializers.ValidationError({"requisition": "This award goes to a purchase order, not a contract."})
        whole = chosen == Award.NextDocument.CONTRACT
        validate_fulfilment(requisition, attrs.get('value', getattr(self.instance, 'value', None)), None if whole else 'services')
        from requisitions.models import PurchaseOrder, Requisition, SingleSourcePurchase
        from requisitions.orders import (
            _check_order_access, awarded_line_prices, finalized_purchase_order_award,
            purchase_order_solicitation,
        )

        kind = attrs.get("kind", getattr(self.instance, "kind", None))
        department = attrs.get("department", getattr(self.instance, "department", None))
        supplier = attrs.get("supplier", getattr(self.instance, "supplier", None))
        value = attrs.get("value", getattr(self.instance, "value", None))
        if (
            kind != ("GOODS" if requisition.request_type == Requisition.RequestType.GOODS else "SERVICES") or requisition.is_archived
            or requisition.status != Requisition.Status.APPROVED
            or (not whole and requisition.request_type not in (Requisition.RequestType.SERVICES, Requisition.RequestType.MIXED))
            or department != requisition.department
        ):
            raise serializers.ValidationError({"requisition": "Use the correct contract type and department for the approved request."})
        request = self.context.get("request")
        if self.instance is None and request:
            _check_order_access(request, requisition)
        from requisitions.award_budget import approved_amount

        approved = approved_amount(requisition)
        goods_commitment = 0
        if requisition.request_type == Requisition.RequestType.MIXED and not whole:
            goods_commitment = PurchaseOrder.objects.filter(requisition=requisition).values_list("total", flat=True).first() or 0
        if value is None or value + goods_commitment > approved:
            raise serializers.ValidationError({"value": "The contract exceeds the approved requisition amount. If the award is above it, ask Finance to approve the higher award amount first."})
        solicitation = purchase_order_solicitation(requisition)
        if solicitation:
            award = finalized_purchase_order_award(solicitation)
            if not award or award.winning_quote.invitation.supplier_id != supplier.pk:
                raise serializers.ValidationError({"supplier": "Use the supplier on the finalized award."})
            items = list(requisition.items.select_related("catalogue_item"))
            quote = award.winning_quote
            prices = awarded_line_prices(requisition, solicitation, quote, items)
            service_items = (
                [item for item in items if item.item_type == Requisition.RequestType.SERVICES]
                if requisition.request_type == Requisition.RequestType.MIXED and not whole else items
            )
            if service_items and all(item.pk in prices for item in service_items):
                expected = sum(prices[item.pk] * item.quantity for item in service_items)
            elif (whole or requisition.request_type == Requisition.RequestType.SERVICES) and not solicitation.request_links.exclude(requisition=requisition).exists():
                expected = quote.amount
            else:
                raise serializers.ValidationError({"value": "The winning quote must cover the items on this request."})
            if self.instance is None:
                attrs["award"] = award
                attrs["winning_quote"] = quote
                attrs["service_lines"] = [
                    {"requisition_item": item.pk, "name": item.display_name, "quantity": item.quantity,
                     "unit": item.unit, "unit_price": str(prices[item.pk]) if item.pk in prices else None}
                    for item in service_items
                ]
            if value != expected:
                raise serializers.ValidationError({"value": "Use the awarded amount for this request."})
        else:
            if not SingleSourcePurchase.objects.filter(requisition=requisition, supplier=supplier).exists():
                raise serializers.ValidationError({"supplier": "Use the supplier on an approved sourcing decision."})
            items = requisition.items.select_related("catalogue_item")
            if requisition.request_type == Requisition.RequestType.MIXED and not whole:
                items = items.filter(item_type=Requisition.RequestType.SERVICES)
            items = list(items)
            if not items or any(not item.estimated_unit_cost or item.estimated_unit_cost <= 0 for item in items):
                raise serializers.ValidationError({"value": "Price the approved service lines before creating the contract."})
            if value != sum(item.estimated_unit_cost * item.quantity for item in items):
                raise serializers.ValidationError({"value": "Use the approved single-source services amount."})
            if self.instance is None:
                attrs["service_lines"] = [
                    {"requisition_item": item.pk, "name": item.display_name, "quantity": item.quantity,
                     "unit_price": str(item.estimated_unit_cost)}
                    for item in items
                ]


class EventSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = ContractEvent
        fields = ["id", "action", "reason", "changes", "actor_name", "created_at"]

    def get_actor_name(self, obj):
        return person(obj.actor)


class MilestoneSerializer(serializers.ModelSerializer):
    class Meta:
        model = ContractMilestone
        fields = [
            "id",
            "title",
            "due_date",
            "obligation",
            "amount",
            "completed_at",
            "completion_notes",
        ]
        read_only_fields = ["completed_at", "completion_notes"]


class DocumentSerializer(serializers.ModelSerializer):
    added_by = serializers.SerializerMethodField()

    class Meta:
        model = ContractDocument
        fields = ["id", "title", "file", "uploaded_at", "added_by"]
        read_only_fields = ["uploaded_at"]

    def validate_file(self, value):
        return validate_document(value)

    def get_added_by(self, obj):
        return person(obj.uploaded_by)


class EvidenceSerializer(serializers.ModelSerializer):
    submitted_by_name = serializers.SerializerMethodField()
    reviewed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ServiceEvidence
        fields = [
            "id",
            "milestone",
            "title",
            "description",
            "delivered_on",
            "file",
            "status",
            "reason",
            "submitted_by_name",
            "reviewed_by_name",
            "reviewed_at",
            "created_at",
        ]
        read_only_fields = ["status", "reason", "reviewed_at", "created_at"]

    def validate(self, attrs):
        contract = self.context.get("contract")
        milestone = attrs.get("milestone")
        if contract and contract.requisition_id and milestone is None:
            raise serializers.ValidationError({"milestone": "Select the milestone covered by this evidence."})
        if milestone and (not contract or milestone.contract_id != contract.pk):
            raise serializers.ValidationError({"milestone": "Select a milestone on this contract."})
        return attrs

    def validate_delivered_on(self, value):
        from django.utils import timezone
        from zoneinfo import ZoneInfo

        if value > timezone.localdate(timezone=ZoneInfo("Africa/Kampala")):
            raise serializers.ValidationError("Delivery date cannot be in the future.")
        return value

    def validate_file(self, value):
        return validate_document(value)

    def get_submitted_by_name(self, obj):
        return person(obj.submitted_by)

    def get_reviewed_by_name(self, obj):
        return person(obj.reviewed_by)


class ChangeSerializer(serializers.ModelSerializer):
    added_by = serializers.SerializerMethodField()

    class Meta:
        model = ContractChange
        fields = [
            "id",
            "kind",
            "reason",
            "proposed_end_date",
            "proposed_value",
            "status",
            "decision_reason",
            "added_by",
            "reviewed_at",
            "created_at",
        ]
        read_only_fields = ["status", "decision_reason", "reviewed_at", "created_at"]

    def get_added_by(self, obj):
        return person(obj.proposed_by)

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError("Explain why this change is needed.")
        return value.strip()

    def validate(self, attrs):
        contract = self.context["contract"]
        end = attrs.get("proposed_end_date")
        if attrs["kind"] in {"RENEWAL", "EXTENSION"} and (
            end is None or end <= contract.end_date
        ):
            raise serializers.ValidationError(
                {"proposed_end_date": "Choose a date after the current end date."}
            )
        if end and end < contract.start_date:
            raise serializers.ValidationError(
                {"proposed_end_date": "End date cannot precede the start date."}
            )
        if attrs.get("proposed_value") is not None and attrs["proposed_value"] <= 0:
            raise serializers.ValidationError(
                {"proposed_value": "Enter a positive value."}
            )
        if (
            attrs["kind"] == "VARIATION"
            and end is None
            and attrs.get("proposed_value") is None
        ):
            raise serializers.ValidationError(
                "Provide a revised value or end date for the variation."
            )
        return attrs
