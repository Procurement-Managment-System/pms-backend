"""Read-only auditor views over a request and everything linked to it."""

from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import CanAccessAudit

from .models import AuditFinding, AuditLog
from .serializers import AuditLogSerializer


class _RequisitionVisibility:
    """Expose the requisition mixin's queryset outside a business view."""

    def __init__(self, request):
        from requisitions.views import RequisitionAccessMixin

        self.request = request
        self._mixin = RequisitionAccessMixin()

    def queryset(self):
        self._mixin.request = self.request
        return self._mixin.get_queryset()


def visible_requisition(request, pk):
    return get_object_or_404(_RequisitionVisibility(request).queryset(), pk=pk)


def requisition_solicitations(requisition):
    from requisitions.models import Solicitation

    ids = set(requisition.solicitations.values_list("pk", flat=True))
    ids.update(
        requisition.sourcing_document_links.values_list("solicitation_id", flat=True)
    )
    return Solicitation.objects.filter(pk__in=ids).order_by("pk")


def requisition_quotes(requisition):
    from requisitions.models import SupplierQuote

    solicitation_ids = list(requisition_solicitations(requisition).values_list("pk", flat=True))
    return SupplierQuote.objects.filter(
        invitation__solicitation_id__in=solicitation_ids
    ).order_by("pk")


def _reference_for(record_type, record):
    if record_type == "requisition":
        return f"REQ-{record.pk:04d}"
    if record_type in {"rfq", "quote", "purchase_order"}:
        return record.reference
    if record_type == "goods_receipt":
        return record.number
    if record_type == "invoice":
        return record.invoice_number
    if record_type == "payment":
        return record.transaction_reference
    if record_type == "audit_event":
        return record.object_repr or f"EVT-{record.pk}"
    return str(record.pk)


class AuditRequestPanelView(APIView):
    """One request with its links, files and open issues."""

    permission_classes = [CanAccessAudit]

    def get(self, request, pk):
        requisition = visible_requisition(request, pk)
        solicitations = list(requisition_solicitations(requisition))
        quotes = list(requisition_quotes(requisition))
        purchase_order = getattr(requisition, "purchase_order", None)
        goods_receipts = (
            list(purchase_order.goods_receipts.order_by("pk")) if purchase_order else []
        )

        links = []
        for solicitation in solicitations:
            links.append({
                "type": "rfq",
                "id": solicitation.pk,
                "reference": solicitation.reference,
                "status": solicitation.effective_status,
            })
        for quote in quotes:
            links.append({
                "type": "quote",
                "id": quote.pk,
                "reference": quote.reference,
                "status": quote.status,
            })
        if purchase_order is not None:
            links.append({
                "type": "purchase_order",
                "id": purchase_order.pk,
                "reference": purchase_order.reference,
                "status": purchase_order.delivery_status,
            })
        for receipt in goods_receipts:
            links.append({
                "type": "goods_receipt",
                "id": receipt.pk,
                "reference": receipt.number,
                "status": receipt.status,
            })
            for sync in receipt.sage_sync_records.order_by("pk"):
                links.append({
                    "type": "sage_sync",
                    "id": sync.pk,
                    "reference": receipt.number,
                    "status": sync.status,
                })
        for invoice in requisition.invoices.order_by("pk"):
            links.append({
                "type": "invoice",
                "id": invoice.pk,
                "reference": invoice.invoice_number,
                "status": invoice.status,
            })
        for payment in requisition.payments.order_by("pk"):
            links.append({
                "type": "payment",
                "id": payment.pk,
                "reference": payment.transaction_reference,
                "status": payment.status,
            })

        files = [
            {
                "id": attachment.pk,
                "name": attachment.original_name,
                "source": "requisition",
                "uploaded_at": attachment.uploaded_at.isoformat(),
                "download_url": f"/api/audit/documents/{attachment.pk}/download/?type=requisition",
            }
            for attachment in requisition.attachments.order_by("uploaded_at", "pk")
        ]
        from requisitions.models import SupplierQuoteAttachment

        quote_ids = [quote.pk for quote in quotes]
        files.extend(
            {
                "id": attachment.pk,
                "name": attachment.original_name,
                "source": "quote",
                "uploaded_at": attachment.uploaded_at.isoformat(),
                "download_url": f"/api/audit/documents/{attachment.pk}/download/?type=quote",
            }
            for attachment in SupplierQuoteAttachment.objects.filter(
                quote_id__in=quote_ids
            ).order_by("uploaded_at", "pk")
        )

        open_issues = [
            {
                "id": issue.pk,
                "reference": issue.reference,
                "title": issue.title,
                "severity": issue.severity,
                "stage": issue.status,
                "due_date": issue.due_date,
            }
            for issue in AuditFinding.objects.filter(
                record_type="requisition", record_id=str(requisition.pk)
            ).exclude(status=AuditFinding.Status.CLOSED).order_by("-created_at", "-pk")
        ]

        return Response({
            "reference": f"REQ-{requisition.pk:04d}",
            "links": links,
            "files": files,
            "open_issues": open_issues,
        })


def _history_queryset(requisition):
    from deliveries.models import Delivery
    from invoices.models import SupplierInvoice
    from requisitions.models import (
        Award,
        BidEvaluation,
        PurchaseOrderDeliveryUpdate,
        QuotationDocument,
        RequisitionAttachment,
        RequisitionItem,
        RequisitionPayment,
        RequisitionReview,
        SolicitationClarification,
        SolicitationInvitation,
        SupplierQuote,
        SupplierQuoteAttachment,
    )
    from stores.models import DeliveryDiscrepancy, GoodsReceipt, SageSyncRecord

    ids = {
        "requisitions.Requisition": {requisition.pk},
        "requisitions.RequisitionItem": set(
            requisition.items.values_list("pk", flat=True)
        ),
        "requisitions.RequisitionAttachment": set(
            req_attachment_pks(requisition)
        ),
        "requisitions.RequisitionReview": set(
            requisition.reviews.values_list("pk", flat=True)
        ),
    }

    solicitations = list(requisition_solicitations(requisition))
    solicitation_ids = [solicitation.pk for solicitation in solicitations]
    ids["requisitions.Solicitation"] = set(solicitation_ids)
    ids["requisitions.SolicitationInvitation"] = set(
        SolicitationInvitation.objects.filter(
            solicitation_id__in=solicitation_ids
        ).values_list("pk", flat=True)
    )
    ids["requisitions.SolicitationClarification"] = set(
        SolicitationClarification.objects.filter(
            solicitation_id__in=solicitation_ids
        ).values_list("pk", flat=True)
    )
    ids["requisitions.QuotationDocument"] = set(
        solicitation.prepared_quotation_id
        for solicitation in solicitations
        if solicitation.prepared_quotation_id
    )

    quotes = list(requisition_quotes(requisition))
    quote_ids = [quote.pk for quote in quotes]
    ids["requisitions.SupplierQuote"] = set(quote_ids)
    ids["requisitions.SupplierQuoteAttachment"] = set(
        SupplierQuoteAttachment.objects.filter(
            quote_id__in=quote_ids
        ).values_list("pk", flat=True)
    )
    ids["requisitions.BidEvaluation"] = set(
        BidEvaluation.objects.filter(requisition=requisition).values_list("pk", flat=True)
    )
    ids["requisitions.Award"] = set(
        Award.objects.filter(requisition=requisition).values_list("pk", flat=True)
    )

    purchase_order = getattr(requisition, "purchase_order", None)
    ids["requisitions.PurchaseOrder"] = (
        {purchase_order.pk} if purchase_order else set()
    )
    ids["requisitions.PurchaseOrderDeliveryUpdate"] = set(
        PurchaseOrderDeliveryUpdate.objects.filter(
            purchase_order_id=purchase_order.pk
        ).values_list("pk", flat=True)
    ) if purchase_order else set()

    delivery = Delivery.objects.filter(requisition=requisition).first()
    ids["deliveries.Delivery"] = {delivery.pk} if delivery else set()

    receipts = list(
        GoodsReceipt.objects.filter(purchase_order_id=purchase_order.pk)
    ) if purchase_order else []
    receipt_ids = [receipt.pk for receipt in receipts]
    ids["stores.GoodsReceipt"] = set(receipt_ids)
    ids["stores.DeliveryDiscrepancy"] = set(
        DeliveryDiscrepancy.objects.filter(
            receipt_id__in=receipt_ids
        ).values_list("pk", flat=True)
    )
    ids["stores.SageSyncRecord"] = set(
        SageSyncRecord.objects.filter(
            receipt_id__in=receipt_ids
        ).values_list("pk", flat=True)
    )

    ids["invoices.SupplierInvoice"] = set(
        SupplierInvoice.objects.filter(requisition=requisition).values_list("pk", flat=True)
    )
    ids["requisitions.RequisitionPayment"] = set(
        RequisitionPayment.objects.filter(requisition=requisition).values_list("pk", flat=True)
    )

    query = Q()
    for label, values in ids.items():
        if values:
            query |= Q(object_type=label, object_id__in=[str(value) for value in values])
    if not query:
        return AuditLog.objects.none()
    return AuditLog.objects.select_related("actor").filter(query)


def req_attachment_pks(requisition):
    from requisitions.models import RequisitionAttachment

    return RequisitionAttachment.objects.filter(
        requisition=requisition
    ).values_list("pk", flat=True)


class AuditRequestHistoryView(APIView):
    """The audit trail for a request and all of its linked records."""

    permission_classes = [CanAccessAudit]

    def get(self, request, pk):
        requisition = visible_requisition(request, pk)
        queryset = _history_queryset(requisition).order_by("-created_at", "-pk")
        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(
            AuditLogSerializer(page, many=True).data
        )


def full_history(requisition):
    """The trail of a request and of the follow-on requests made from it."""
    query = _history_queryset(requisition)
    for child in requisition.fulfilment_requests.all():
        query = query | _history_queryset(child)
    return query.distinct()


class AuditRequestHistoryExportView(APIView):
    """The whole audit trail of a request as one CSV file (UAT 22 Dec, section 10).

    Request, reviews and approvals, sourcing, award, order or contract, delivery
    and payment, oldest first, so it reads as the story of the request.
    """

    permission_classes = [CanAccessAudit]

    def get(self, request, pk):
        import csv
        from io import StringIO
        from django.http import HttpResponse
        from django.utils import timezone

        from audit.services import record_audit

        requisition = visible_requisition(request, pk)
        reference = f"REQ-{requisition.pk:04d}"
        buffer = StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["Request", reference, requisition.title])
        writer.writerow(["Requester", requisition.requester.get_full_name() or requisition.requester.get_username()])
        writer.writerow(["Status", requisition.get_status_display()])
        writer.writerow(["Exported", timezone.localtime().strftime("%d %b %Y %H:%M"),
                         request.user.get_full_name() or request.user.get_username()])
        writer.writerow([])
        writer.writerow(["When", "Who", "Role", "Action", "Record", "Record id", "Details"])
        for row in full_history(requisition).order_by("created_at", "pk"):
            who = row.actor_name_snapshot or (
                (row.actor.get_full_name() or row.actor.get_username()) if row.actor_id else "System")
            writer.writerow([
                timezone.localtime(row.created_at).strftime("%d %b %Y %H:%M"), who, row.actor_role,
                row.get_action_display() if hasattr(row, "get_action_display") else row.action,
                row.object_type, row.object_id, row.details,
            ])
        record_audit(action="view", module="audit", request=request, instance=requisition,
                     details=f"Audit trail of {reference} exported.")
        response = HttpResponse(buffer.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{reference}-audit-trail.csv"'
        return response
