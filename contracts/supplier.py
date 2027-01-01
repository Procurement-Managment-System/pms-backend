"""The supplier's side of a contract: see it, download its documents and acknowledge it.

A supplier sees only its own contracts, and only once they are approved: drafts and
contracts still under review stay internal.
"""

import logging

from django.conf import settings
from django.db import transaction
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import IsActiveSupplier

from .models import Contract, ContractDocument

logger = logging.getLogger(__name__)

#: Contracts a supplier can see: approved ones, and how they ended.
SUPPLIER_VISIBLE = (Contract.Status.APPROVED, Contract.Status.CLOSED, Contract.Status.TERMINATED)


class SupplierMilestoneSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField()
    due_date = serializers.DateField()
    obligation = serializers.CharField()
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    completed_at = serializers.DateTimeField(allow_null=True)


class SupplierContractSerializer(serializers.ModelSerializer):
    reference = serializers.CharField(read_only=True)
    display_status = serializers.CharField(read_only=True)
    award_reference = serializers.SerializerMethodField()
    milestones = SupplierMilestoneSerializer(many=True, read_only=True)
    documents = serializers.SerializerMethodField()

    class Meta:
        model = Contract
        fields = [
            "id", "reference", "title", "kind", "value", "currency", "start_date", "end_date",
            "notice_days", "description", "obligations", "status", "display_status",
            "requisition", "award", "award_reference", "milestones", "documents",
            "supplier_acknowledged_at", "supplier_acknowledgement_note",
        ]

    def get_award_reference(self, obj):
        return obj.award.reference if obj.award_id else None

    def get_documents(self, obj):
        return [
            {"id": document.pk, "title": document.title, "uploaded_at": document.uploaded_at}
            for document in obj.documents.all()
        ]


class AcknowledgeSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, max_length=2000)


def supplier_contracts(supplier):
    return (
        Contract.objects.filter(supplier=supplier, status__in=SUPPLIER_VISIBLE)
        .select_related("award")
        .prefetch_related("milestones", "documents")
    )


def _contract(request, pk, *, lock=False):
    queryset = supplier_contracts(request.supplier)
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    try:
        return queryset.get(pk=pk)
    except Contract.DoesNotExist:
        raise NotFound("Contract not found.")


class SupplierContractListView(APIView):
    permission_classes = [IsActiveSupplier]

    def get(self, request):
        contracts = supplier_contracts(request.supplier).order_by("-start_date", "-pk")
        return Response(SupplierContractSerializer(contracts, many=True).data)


class SupplierContractDetailView(APIView):
    permission_classes = [IsActiveSupplier]

    def get(self, request, pk):
        return Response(SupplierContractSerializer(_contract(request, pk)).data)


class SupplierContractDocumentView(APIView):
    permission_classes = [IsActiveSupplier]

    def get(self, request, pk, document_id):
        contract = _contract(request, pk)
        document = get_object_or_404(ContractDocument, pk=document_id, contract=contract)
        return FileResponse(
            document.file.open("rb"), as_attachment=True,
            filename=document.file.name.rsplit("/", 1)[-1],
        )


class SupplierContractAcknowledgeView(APIView):
    permission_classes = [IsActiveSupplier]

    def post(self, request, pk):
        form = AcknowledgeSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        with transaction.atomic():
            contract = _contract(request, pk, lock=True)
            if contract.status != Contract.Status.APPROVED:
                raise serializers.ValidationError("Only an approved, open contract can be acknowledged.")
            if contract.supplier_acknowledged_at:
                raise serializers.ValidationError("This contract has already been acknowledged.")
            contract.supplier_acknowledged_at = timezone.now()
            contract.supplier_acknowledged_by = request.user
            contract.supplier_acknowledgement_note = form.validated_data.get("note", "").strip()
            contract.save(update_fields=[
                "supplier_acknowledged_at", "supplier_acknowledged_by", "supplier_acknowledgement_note",
            ])
            contract.events.create(
                actor=request.user, action="SUPPLIER_ACKNOWLEDGED",
                reason=contract.supplier_acknowledgement_note,
            )
            record_audit(
                action=AuditLog.Action.UPDATE, module="contracts", request=request, instance=contract,
                details=f"{contract.reference} acknowledged by supplier.",
            )
        from .views import notify

        note = f" Note: {contract.supplier_acknowledgement_note}" if contract.supplier_acknowledgement_note else ""
        notify(contract, "Contract acknowledged", f"{request.supplier.name} acknowledged the contract.{note}", also=[contract.created_by])
        return Response(SupplierContractSerializer(_contract(request, pk)).data)


def tell_supplier_contract_approved(contract_id):
    """Tell the supplier, in the portal and by email, that its contract is approved."""
    from core.email import email_transport_configured, procurement_email
    from notifications.services import notify_users
    from requisitions.award_emails import supplier_portal_url

    contract = Contract.objects.select_related("supplier").get(pk=contract_id)
    supplier = contract.supplier
    message = (
        f"{contract.reference}: {contract.title} is approved, UGX {contract.value:,.0f}, "
        f"{contract.start_date:%d %b %Y} to {contract.end_date:%d %b %Y}. "
        "Review it and acknowledge it in the supplier portal."
    )
    notify_users(
        [account.user for account in supplier.accounts.select_related("user").filter(user__is_active=True)],
        event="general", title="Contract approved", message=message, related=contract,
        deduplication_key=f"contract-approved:{contract.pk}",
    )
    if not (supplier.email and email_transport_configured()):
        return
    portal_url = supplier_portal_url()
    try:
        procurement_email(
            f"Contract {contract.reference}",
            f"Your contract {contract.reference}, {contract.title}, has been approved.\n"
            f"Value: UGX {contract.value:,.2f}\n"
            f"Period: {contract.start_date:%d %b %Y} to {contract.end_date:%d %b %Y}\n"
            f"To read it, download its documents and acknowledge it, sign in to the supplier portal: {portal_url}",
            settings.DEFAULT_FROM_EMAIL, [supplier.email],
            branding={
                "title": "Contract approved",
                "reference": contract.reference,
                "action_url": portal_url,
                "action_label": "Open supplier portal",
            },
        ).send(fail_silently=False)
    except Exception:
        # The approval stands; the supplier still sees the contract in the portal.
        logger.exception("Contract approval email to the supplier failed for %s", contract.reference)
