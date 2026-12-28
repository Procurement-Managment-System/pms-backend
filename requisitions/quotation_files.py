"""Prepare quotation requirements independently of supplier selection and bidding."""
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from drf_spectacular.utils import extend_schema, inline_serializer
from drf_spectacular.types import OpenApiTypes

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import CanAccessProcurement, acts_as_admin
from configuration.services import organisation_today
from .models import QuotationDocument, QuotationDocumentItem, Requisition, RequisitionItem
from .quotation_templates import generate_quotation_file


def available_items(user):
    return RequisitionItem.objects.filter(
        requisition__status=Requisition.Status.APPROVED,
        requisition__archived_at__isnull=True,
        quotation_file_line__isnull=True,
        requisition__single_source_purchase__isnull=True,
        requisition__purchase_order__isnull=True,
    ).exclude(requisition__requester=user).exclude(
        requisition__solicitations__prepared_quotation__isnull=True,
        requisition__solicitations__isnull=False,
    ).exclude(
        requisition__sourcing_document_links__solicitation__prepared_quotation__isnull=True,
        requisition__sourcing_document_links__isnull=False,
    ).select_related(
        "catalogue_item__category_record", "requisition__school", "requisition__department",
    ).order_by("requisition_id", "pk")


def item_data(item):
    request = item.requisition
    catalogue = item.catalogue_item
    category = (catalogue.category_record.name if catalogue.category_record_id else catalogue.category) if catalogue else "Other"
    return {
        "id": item.pk, "requisition_id": request.pk, "reference": f"REQ-{request.pk:04d}",
        "item_type": item.item_type, "name": item.display_name, "category": category or "Other",
        "details": "\n".join(filter(None, [item.notes, catalogue.description if catalogue else item.custom_details,
                                          request.technical_specifications])),
        "unit": item.unit or (catalogue.unit if catalogue else ""), "quantity": item.quantity,
        "school": request.school.name if request.school_id else "",
        "department": request.department.name if request.department_id else "",
        "required_date": request.required_date.isoformat() if request.required_date else None,
    }


class ProposalEntry(serializers.Serializer):
    id = serializers.CharField(max_length=100)
    name = serializers.CharField(max_length=255)


class ProposalDeliverable(ProposalEntry):
    acceptance = serializers.CharField(required=False, allow_blank=True, max_length=255)
    target_date = serializers.DateField(required=False)

    def validate(self, attrs):
        if "target_date" in attrs:
            attrs["target_date"] = attrs["target_date"].isoformat()
        return attrs


class ProposalSubmission(ProposalEntry):
    required = serializers.BooleanField()
    criterion_id = serializers.CharField(max_length=100)


class ProposalCriterion(ProposalEntry):
    weight = serializers.IntegerField(min_value=1, max_value=100)


PROPOSAL_FIELDS = (
    "work_title", "location", "work_window", "finish_by", "deliverables", "submission_items",
    "site_visit_at", "questions_by", "quality_weight", "price_weight", "pass_mark", "criteria",
)


class QuotationInput(serializers.Serializer):
    title = serializers.CharField(max_length=150)
    kind = serializers.ChoiceField(choices=('RFQ', 'RFP'), default='RFQ')
    items = serializers.ListField(child=serializers.IntegerField(min_value=1), min_length=1, max_length=2000, required=False)
    requisition_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), min_length=1, max_length=2000, required=False)
    work_title = serializers.CharField(max_length=255, required=False)
    location = serializers.CharField(max_length=255, required=False)
    work_window = serializers.CharField(max_length=255, required=False)
    finish_by = serializers.DateField(required=False)
    deliverables = ProposalDeliverable(many=True, allow_empty=False, required=False)
    submission_items = ProposalSubmission(many=True, allow_empty=False, required=False)
    site_visit_at = serializers.DateTimeField(required=False, allow_null=True)
    questions_by = serializers.DateTimeField(required=False, allow_null=True)
    quality_weight = serializers.IntegerField(min_value=1, max_value=100, required=False)
    price_weight = serializers.IntegerField(min_value=0, max_value=100, required=False)
    pass_mark = serializers.IntegerField(min_value=1, max_value=100, required=False)
    criteria = ProposalCriterion(many=True, allow_empty=False, required=False)
    required_delivery_date = serializers.DateField(required=False, allow_null=True)
    delivery_place = serializers.CharField(required=False, allow_blank=True, max_length=300)
    overview = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    contact_name = serializers.CharField(required=False, allow_blank=True, max_length=150)
    contact_details = serializers.CharField(required=False, allow_blank=True, max_length=200)
    instructions = serializers.CharField(required=False, allow_blank=True, max_length=5000)

    def validate(self, data):
        if data["kind"] == "RFQ":
            if "requisition_ids" in data:
                raise serializers.ValidationError({"requisition_ids": "Select catalogue items for an RFQ."})
            if not data.get("items"):
                raise serializers.ValidationError({"items": "Select at least one item."})
            return data
        if bool(data.get("items")) == bool(data.get("requisition_ids")):
            raise serializers.ValidationError({"requisition_ids": "Provide either requisition_ids or items."})
        required = set(PROPOSAL_FIELDS) - {"site_visit_at", "questions_by"}
        if missing := required - data.keys():
            raise serializers.ValidationError({field: "This field is required." for field in sorted(missing)})
        for field in ("deliverables", "submission_items", "criteria"):
            if len({entry["id"] for entry in data[field]}) != len(data[field]):
                raise serializers.ValidationError({field: "IDs must be unique."})
        if data["quality_weight"] + data["price_weight"] != 100:
            raise serializers.ValidationError({"price_weight": "Quality and price weights must add up to 100."})
        if sum(entry["weight"] for entry in data["criteria"]) != data["quality_weight"]:
            raise serializers.ValidationError({"criteria": "Criteria weights must add up to the quality weight."})
        criteria_ids = {entry["id"] for entry in data["criteria"]}
        if any(entry["criterion_id"] not in criteria_ids for entry in data["submission_items"]):
            raise serializers.ValidationError({"submission_items": "Each item must reference a quality criterion."})
        site_visit, questions_by = data.get("site_visit_at"), data.get("questions_by")
        if site_visit and questions_by and site_visit >= questions_by:
            raise serializers.ValidationError({"questions_by": "Must be after the site visit."})
        return data

    def validate_requisition_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Select each requisition once.")
        return value

    def validate_items(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Select each item once.")
        return value


class QuotationOutput(serializers.ModelSerializer):
    reference = serializers.CharField(read_only=True)
    sourcing_id = serializers.IntegerField(source="sourcing_solicitation.id", read_only=True, allow_null=True, default=None)
    closing_at = serializers.DateTimeField(source="sourcing_solicitation.closing_at", read_only=True, default=None)
    opening_at = serializers.DateTimeField(source="sourcing_solicitation.opening_at", read_only=True, default=None)

    class Meta:
        model = QuotationDocument
        fields = ["id", "reference", "title", "created_at", "content", "sourcing_id", "closing_at", "opening_at"]
        read_only_fields = fields


def document_data(document):
    sourcing = getattr(document, "sourcing_solicitation", None)
    return {"id": document.pk, "reference": document.reference, "title": document.title,
            "created_at": document.created_at.isoformat(), "content": document.content,
            "sourcing_id": sourcing.pk if sourcing else None,
            "closing_at": sourcing.closing_at.isoformat() if sourcing else None,
            "opening_at": sourcing.opening_at.isoformat() if sourcing and sourcing.opening_at else None}


class QuotationAccess(APIView):
    permission_classes = [IsAuthenticated, CanAccessProcurement]


class QuotationCandidatesView(QuotationAccess):
    @extend_schema(tags=["RFQ files"], responses=inline_serializer(name="QuotationCandidate", many=True, fields={
        "id": serializers.IntegerField(), "requisition_id": serializers.IntegerField(),
        "reference": serializers.CharField(), "name": serializers.CharField(), "category": serializers.CharField(),
        "details": serializers.CharField(), "unit": serializers.CharField(), "quantity": serializers.IntegerField(),
        "school": serializers.CharField(), "department": serializers.CharField(), "required_date": serializers.DateField(allow_null=True),
    }))
    def get(self, request):
        return Response([item_data(item) for item in available_items(request.user)])


class QuotationFilesView(QuotationAccess):
    @extend_schema(tags=["RFQ files"], responses=QuotationOutput(many=True))
    def get(self, request):
        return Response([document_data(document) for document in QuotationDocument.objects.select_related("sourcing_solicitation")])

    @transaction.atomic
    @extend_schema(tags=["RFQ files"], request=QuotationInput, responses={201: QuotationOutput})
    def post(self, request):
        serializer = QuotationInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        ids = data.get("items", [])
        explicit_requests = data.get("requisition_ids") if data["kind"] == "RFP" else None
        request_ids = explicit_requests or RequisitionItem.objects.filter(pk__in=ids).values_list("requisition_id", flat=True)
        # Use the same lock order as competitive sourcing; availability is rechecked under the locks.
        requests = list(Requisition.objects.select_for_update().filter(pk__in=request_ids).order_by("pk"))
        candidates = available_items(request.user)
        if explicit_requests:
            chosen = list(candidates.filter(requisition_id__in=explicit_requests))
            all_items = set(RequisitionItem.objects.filter(requisition_id__in=explicit_requests).values_list("pk", flat=True))
            if {item.requisition_id for item in chosen} != set(explicit_requests) or {item.pk for item in chosen} != all_items:
                raise ValidationError({"requisition_ids": "Some approved requisitions are unavailable."})
        else:
            items = {item.pk: item for item in candidates.filter(pk__in=ids)}
            if len(items) != len(ids):
                raise ValidationError({"items": "Some items are unavailable. Refresh and select again."})
            chosen = [items[pk] for pk in ids]
        schools = {requisition.school_id: requisition.school for requisition in requests if requisition.school_id}
        proposal = {}
        if data["kind"] == "RFP":
            for field in PROPOSAL_FIELDS:
                value = data.get(field)
                proposal[field] = value.isoformat() if hasattr(value, "isoformat") else value
            proposal["requisition_ids"] = [requisition.pk for requisition in requests]
        content = {
            "kind": data["kind"],
            "schools": [{"name": school.name, "address": school.address, "phone": school.phone} for school in schools.values()],
            "items": [item_data(item) for item in chosen],
            **proposal,
            "required_delivery_date": data.get("required_delivery_date").isoformat() if data.get("required_delivery_date") else None,
            "instructions": data.get("instructions", ""),
            "issued_on": organisation_today().isoformat(),
            **{field: data[field] for field in ("delivery_place", "contact_name", "contact_details", "overview") if field in data},
        }
        document = QuotationDocument.objects.create(title=data["title"], content=content, created_by=request.user)
        QuotationDocumentItem.objects.bulk_create([QuotationDocumentItem(document=document, item=item) for item in chosen])
        record_audit(action=AuditLog.Action.CREATE, module="requisitions", request=request, instance=document,
                     details="Quotation file prepared from approved items.")
        return Response(document_data(document), status=201)


class QuotationFileDetailView(QuotationAccess):
    @transaction.atomic
    @extend_schema(tags=["RFQ files"], responses={204: None})
    def delete(self, request, pk):
        document = get_object_or_404(QuotationDocument.objects.select_for_update(), pk=pk)
        if document.created_by_id != request.user.pk and not acts_as_admin(request.user):
            raise PermissionDenied("Only the author or an administrator can remove this file.")
        if hasattr(document, "sourcing_solicitation"):
            raise ValidationError("This file is linked to a sourcing document and cannot be removed.")
        record_audit(action=AuditLog.Action.DELETE, module="requisitions", request=request, instance=document,
                     details="Quotation file removed; approved items released.")
        document.delete()
        return Response(status=204)


class QuotationFileDownloadView(QuotationAccess):
    @extend_schema(tags=["RFQ files"], responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    def get(self, request, pk):
        document = get_object_or_404(QuotationDocument, pk=pk)
        format = request.query_params.get("file_format", "xlsx")
        if format not in ("xlsx", "docx", "pdf"):
            raise ValidationError({"file_format": "Choose PDF, Excel or Word."})
        if hasattr(document, "sourcing_solicitation"):
            from .sourcing_documents import generate_document
            content, mime = generate_document(document.sourcing_solicitation, format)
        else:
            content, mime = generate_quotation_file(document, format)
        record_audit(action=AuditLog.Action.VIEW, module="requisitions", request=request, instance=document,
                     details=f"Quotation file downloaded as {format}.")
        response = HttpResponse(content, content_type=mime)
        kind = document.content.get("kind", "RFQ")
        response["Content-Disposition"] = f'attachment; filename="{kind}-{document.pk:06d}.{format}"'
        response["Cache-Control"] = "private, no-store"
        return response
