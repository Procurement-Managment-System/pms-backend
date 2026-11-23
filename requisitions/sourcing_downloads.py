from io import BytesIO
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from django.db import transaction
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema

from core.permissions import CanAccessProcurement
from .models import Solicitation, Requisition, RequisitionAttachment
from .sourcing import supplier_invitation
from .sourcing_documents import generate_document, document_data
from .serializers import SolicitationSerializer, SolicitationPublishSerializer
from .sourcing import save_solicitation, publish_solicitation


class SolicitationOptionsView(APIView):
    permission_classes = [CanAccessProcurement]

    def get(self, request):
        from configuration.services import get_setting
        return Response({"minimum_suppliers": max(1, int(get_setting("procurement.rfq_min_suppliers", 3)))})


class SolicitationBatchView(APIView):
    permission_classes = [CanAccessProcurement]

    @transaction.atomic
    def post(self, request):
        payloads = request.data.get("documents")
        if not isinstance(payloads, list) or not payloads:
            raise ValidationError({"documents": "Include at least one document."})
        serializers = []
        request_ids = set()
        document_ids = set()
        for payload in payloads:
            if not isinstance(payload, dict):
                raise ValidationError({"documents": "Use document records."})
            existing = get_object_or_404(Solicitation, pk=payload["id"]) if "id" in payload else None
            if existing and existing.pk in document_ids:
                raise ValidationError({"documents": "Include each saved document only once."})
            if existing:
                document_ids.add(existing.pk)
            serializer = SolicitationSerializer(existing, data=payload, context={"request": request})
            serializer.is_valid(raise_exception=True)
            request_ids.update(item.pk for item in serializer.validated_data.get("requisitions", []))
            if serializer.validated_data.get("requisition"):
                request_ids.add(serializer.validated_data["requisition"].pk)
            if existing:
                request_ids.add(existing.requisition_id)
                request_ids.update(existing.request_links.values_list("requisition_id", flat=True))
            serializers.append(serializer)
        # Use the same global request-lock order even when batches group lots differently.
        list(Requisition.objects.select_for_update().filter(pk__in=request_ids).order_by("pk"))
        records = []
        for serializer in serializers:
            save_solicitation(serializer, request)
            records.append(serializer.instance)
        return Response(SolicitationSerializer(records, many=True, context={"request": request}).data, status=201)


class SolicitationBatchPublishView(APIView):
    permission_classes = [CanAccessProcurement]

    @transaction.atomic
    def post(self, request):
        ids = request.data.get("documents")
        if not isinstance(ids, list) or not ids or any(type(pk) is not int for pk in ids) or len(ids) != len(set(ids)):
            raise ValidationError({"documents": "Select distinct saved document identifiers."})
        serializer = SolicitationPublishSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        selected = Solicitation.objects.filter(pk__in=ids)
        request_ids = set(selected.values_list("requisition_id", flat=True))
        request_ids.update(pk for pk in selected.values_list("request_links__requisition_id", flat=True) if pk is not None)
        list(Requisition.objects.select_for_update().filter(pk__in=request_ids).order_by("pk"))
        records = []
        for pk in sorted(ids):
            item = get_object_or_404(Solicitation, pk=pk)
            records.append(publish_solicitation(item, serializer.validated_data["suppliers"], request))
        return Response(SolicitationSerializer(records, many=True, context={"request": request}).data)


class SolicitationDownloadView(APIView):
    permission_classes = [CanAccessProcurement]

    def get(self, request, pk):
        item = get_object_or_404(Solicitation, pk=pk)
        format = request.query_params.get("file_format", "pdf")
        content, mime = generate_document(item, format)
        return FileResponse(BytesIO(content), content_type=mime, as_attachment=True, filename=f"{item.reference}.{format}")


class SupplierDocumentDownloadView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        tags=["SUPPLIER RFQS"],
        parameters=[OpenApiParameter("file_format", str, enum=["pdf", "docx"], default="pdf")],
        responses={
            (200, "application/pdf"): OpenApiTypes.BINARY,
            (200, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"): OpenApiTypes.BINARY,
        },
    )
    def get(self, request, token):
        item = supplier_invitation(token).solicitation
        format = request.query_params.get("file_format", "pdf")
        content, mime = generate_document(item, format)
        return FileResponse(BytesIO(content), content_type=mime, as_attachment=True, filename=f"{item.reference}.{format}")


class SupplierAttachmentDownloadView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(tags=["SUPPLIER RFQS"], responses={(200, "*/*"): OpenApiTypes.BINARY})
    def get(self, request, token, pk):
        item = supplier_invitation(token).solicitation
        allowed = [a["id"] for lot in document_data(item)["lots"] for a in lot["attachments"]]
        asset = get_object_or_404(RequisitionAttachment, pk=pk, pk__in=allowed)
        return FileResponse(asset.file.open("rb"), as_attachment=True, filename=asset.original_name)
