"""Authorised downloads for purchase request and supplier quote attachments."""

from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.authentication import SessionAuthentication
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from core.files import private_file_response
from core.permissions import CanAccessProcurement, IsActiveSupplier

from .models import Solicitation, SupplierQuoteAttachment
from .serializers import RequisitionErrorSerializer
from .sourcing import ensure_responses_reviewable
from .views import RequisitionAttachmentFileView

BINARY_RESPONSES = {
    (200, "application/octet-stream"): OpenApiTypes.BINARY,
    403: RequisitionErrorSerializer,
    404: RequisitionErrorSerializer,
}


def visible_requisition(request, pk):
    """Apply exactly the visibility of the requisition detail and file views."""
    view = RequisitionAttachmentFileView()
    view.request = request
    view.args = ()
    view.kwargs = {"pk": pk}
    return view.get_object(pk)


class RequisitionAttachmentDownloadView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = RequisitionAttachmentFileView.permission_classes

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Download a supporting document of a purchase request",
        operation_id="requisition_attachment_download",
        request=None,
        responses=BINARY_RESPONSES,
    )
    def get(self, request, pk, attachment_id):
        requisition = visible_requisition(request, pk)
        attachment = get_object_or_404(requisition.attachments, pk=attachment_id)
        return private_file_response(attachment.file, attachment.original_name)


class SupplierQuotationAttachmentDownloadView(APIView):
    permission_classes = [IsActiveSupplier]

    @extend_schema(
        tags=["SUPPLIER QUOTATIONS"],
        summary="Download an attachment of an owned quotation",
        operation_id="supplier_quotation_attachment_download",
        request=None,
        responses=BINARY_RESPONSES,
    )
    def get(self, request, quotation_id, attachment_id):
        attachment = get_object_or_404(
            SupplierQuoteAttachment,
            pk=attachment_id,
            quote_id=quotation_id,
            quote__invitation__supplier=request.supplier,
        )
        return private_file_response(attachment.file, attachment.original_name)


class SolicitationQuoteAttachmentDownloadView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurement]

    @extend_schema(
        tags=["RFQ / RFP"],
        summary="Download an attachment of a supplier response",
        operation_id="solicitation_quote_attachment_download",
        request=None,
        responses=BINARY_RESPONSES,
    )
    def get(self, request, pk, quote_id, attachment_id):
        solicitation = get_object_or_404(Solicitation, pk=pk)
        ensure_responses_reviewable(solicitation)
        attachment = get_object_or_404(
            SupplierQuoteAttachment,
            pk=attachment_id,
            quote_id=quote_id,
            quote__invitation__solicitation=solicitation,
        )
        response = private_file_response(attachment.file, attachment.original_name)
        record_audit(
            action=AuditLog.Action.VIEW,
            module="requisitions",
            request=request,
            instance=solicitation,
            details=f"Supplier response attachment {attachment.pk} downloaded.",
        )
        return response
