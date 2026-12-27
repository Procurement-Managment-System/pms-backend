from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q, Sum
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from rest_framework import serializers, status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import (
    CanAccessAudit,
    IsActiveUser,
    IsInternalUser,
    IsNotStoreManager,
    is_admin,
    is_auditor,
    is_board_member,
    is_cfo,
)

from shared_auth.grants import (
    CONTRACT_PERMISSION, DEPARTMENT_HEAD_PERMISSION, PROCUREMENT_OFFICER_PERMISSION, SHOP_BUDGET_PERMISSION,
    users_with_permission,
)
from .models import AuditException, AuditEvidence, AuditFinding, AuditLog
from .services import eligible_issue_owners, primary_role, record_audit, snapshot


def record_models():
    from contracts.models import Contract, ContractDocument
    from deliveries.models import Delivery
    from invoices.models import SupplierInvoice
    from requisitions.models import (
        PurchaseOrder, Requisition, RequisitionAttachment, RequisitionPayment,
        Solicitation, SupplierQuote, SupplierQuoteAttachment,
    )

    return {
        "requisition": Requisition,
        "solicitation": Solicitation,
        "quote": SupplierQuote,
        "contract": Contract,
        "purchase_order": PurchaseOrder,
        "goods_receipt": Delivery,
        "invoice": SupplierInvoice,
        "payment": RequisitionPayment,
    }


def json_record(obj):
    data = snapshot(obj)
    for field in obj._meta.concrete_fields:
        if field.get_internal_type() == "FileField" or field.get_internal_type() == "ImageField":
            data.pop(field.name, None)
    data.update({"id": obj.pk, "type": obj._meta.model_name})
    return data


class AuditRecordListView(APIView):
    permission_classes = [CanAccessAudit]

    def get(self, request):
        models = record_models()
        requested_type = request.query_params.get("type")
        wanted = requested_type
        if wanted == "rfq":
            wanted = "solicitation"
        if wanted and wanted not in models:
            return Response({"type": "Unknown record type."}, status=400)
        start_text, end_text = request.query_params.get("date_from"), request.query_params.get("date_to")
        start, end = (parse_date(start_text) if start_text else None), (parse_date(end_text) if end_text else None)
        if (start_text and start is None) or (end_text and end is None):
            return Response({"detail": "Use YYYY-MM-DD for date_from and date_to."}, status=400)
        if start and end and start > end:
            return Response({"date_to": "Use a date on or after date_from."}, status=400)
        records = []
        time_fields = {"requisition": "created_at", "solicitation": "created_at", "quote": "submitted_at",
                       "contract": "created_at", "purchase_order": "generated_at", "goods_receipt": "delivered_at",
                       "invoice": "invoice_date", "payment": "payment_date"}
        for kind, model in models.items():
            if wanted and wanted != kind:
                continue
            qs = model.objects.all().order_by("-pk")
            date_field = time_fields[kind]
            if start:
                lookup = "__date__gte" if date_field.endswith("_at") else "__gte"
                qs = qs.filter(**{f"{date_field}{lookup}": start})
            if end:
                lookup = "__date__lte" if date_field.endswith("_at") else "__lte"
                qs = qs.filter(**{f"{date_field}{lookup}": end})
            for obj in qs[:100]:
                row = json_record(obj)
                row["type"] = requested_type or kind
                records.append(row)
        records.sort(key=lambda row: str(row.get("created_at") or row.get("updated_at") or ""), reverse=True)
        return Response({"count": len(records), "results": records})


class AuditRecordDetailView(APIView):
    permission_classes = [CanAccessAudit]

    def get(self, request, record_type, pk):
        model = record_models().get("solicitation" if record_type == "rfq" else record_type)
        if model is None:
            return Response({"detail": "Unknown record type."}, status=404)
        obj = get_object_or_404(model, pk=pk)
        data = json_record(obj)
        data["type"] = record_type
        object_id = str(obj.pk)
        events = AuditLog.objects.filter(object_id=object_id, object_type=obj._meta.label).order_by("created_at", "pk")
        data["approval_history"] = [
            {"action": event.action, "actor": event.actor_name_snapshot, "at": event.created_at,
             "details": event.details, "changes": event.changes}
            for event in events if event.action in {"approve", "reject", "return"}
        ]
        data["automatic_checks"] = []
        data["attachments"] = []
        data["linked_records"] = []
        if record_type == "requisition":
            from requisitions.models import RequisitionAttachment, RequisitionPayment, RequisitionReview
            from invoices.models import SupplierInvoice
            req = obj
            data["approval_history"] = [{
                "action": review.decision,
                "actor": review.reviewer.get_username() if review.reviewer_id else None,
                "at": review.created_at,
                "details": review.comment,
                "level": review.level.name if review.level_id else None,
            } for review in RequisitionReview.objects.filter(requisition=req).select_related("reviewer", "level")]
            data["attachments"] = [{"id": f.pk, "name": f.original_name,
                                     "download": f"/api/audit/documents/{f.pk}/download/?type=requisition"}
                                    for f in RequisitionAttachment.objects.filter(requisition=req)]
            data["linked_records"] = [
                {"type": "purchase_order", "id": req.purchase_order.pk}
                for _ in [0] if hasattr(req, "purchase_order")
            ] + ([{"type": "solicitation", "id": req.solicitation.pk}] if hasattr(req, "solicitation") else []) \
              + ([{"type": "goods_receipt", "id": req.delivery.pk}] if hasattr(req, "delivery") else []) \
              + [{"type": "invoice", "id": invoice.pk} for invoice in SupplierInvoice.objects.filter(requisition=req)] \
              + [{"type": "payment", "id": payment.pk} for payment in RequisitionPayment.objects.filter(requisition=req)]
            data["amounts"] = {
                "committed": getattr(getattr(req, "purchase_order", None), "total", None),
                "invoiced": SupplierInvoice.objects.filter(requisition=req).aggregate(total=Sum("amount"))["total"] or Decimal("0"),
                "paid": RequisitionPayment.objects.filter(requisition=req).aggregate(total=Sum("amount"))["total"] or Decimal("0"),
            }
            data["automatic_checks"] = [
                {"name": "purchase_order_present", "passed": hasattr(req, "purchase_order")},
                {"name": "invoice_match", "passed": not SupplierInvoice.objects.filter(requisition=req, match_status="MISMATCH").exists()},
                {"name": "payment_status_consistent", "passed": (req.payment_status == "PAID") == RequisitionPayment.objects.filter(requisition=req).exists()},
            ]
        elif record_type == "purchase_order":
            from invoices.models import SupplierInvoice
            from deliveries.models import Delivery
            data["linked_records"] = [{"type": "requisition", "id": obj.requisition_id}]
            data["linked_records"] += [{"type": "invoice", "id": row.pk} for row in SupplierInvoice.objects.filter(purchase_order=obj)]
            receipt = Delivery.objects.filter(requisition_id=obj.requisition_id).first()
            if receipt:
                data["linked_records"].append({"type": "goods_receipt", "id": receipt.pk})
            data["amounts"] = {"ordered": obj.total, "invoiced": SupplierInvoice.objects.filter(purchase_order=obj).exclude(status="REJECTED").aggregate(total=Sum("amount"))["total"] or 0}
        elif record_type == "invoice":
            data["linked_records"] = [{"type": "purchase_order", "id": obj.purchase_order_id}, {"type": "requisition", "id": obj.requisition_id}]
            data["amounts"] = {"invoiced": obj.amount}
            data["attachments"] = [{"id": obj.pk, "name": obj.invoice_number,
                                    "download": f"/api/audit/documents/{obj.pk}/download/?type=invoice"}]
        elif record_type == "payment":
            data["linked_records"] = [{"type": "requisition", "id": obj.requisition_id}]
            data["amounts"] = {"paid": obj.amount}
            data["attachments"] = [{"id": obj.pk, "name": obj.evidence_original_name,
                                    "download": f"/api/audit/documents/{obj.pk}/download/?type=payment"}]
        elif record_type == "goods_receipt":
            data["linked_records"] = [{"type": "requisition", "id": obj.requisition_id}]
        elif record_type == "quote":
            from requisitions.models import SupplierQuoteAttachment
            data["attachments"] = [{"id": f.pk, "name": f.original_name,
                                    "download": f"/api/audit/documents/{f.pk}/download/?type=quote"}
                                   for f in SupplierQuoteAttachment.objects.filter(quote=obj)]
            data["linked_records"] = [{"type": "solicitation", "id": obj.invitation.solicitation_id}]
        elif record_type == "contract":
            from contracts.models import ContractDocument, ServiceEvidence
            data["attachments"] = [{"id": f.pk, "name": f.title,
                                    "download": f"/api/audit/documents/{f.pk}/download/?type=contract"}
                                   for f in ContractDocument.objects.filter(contract=obj)]
            data["attachments"] += [{"id": f.pk, "name": f.title,
                                     "download": f"/api/audit/documents/{f.pk}/download/?type=service_evidence"}
                                    for f in ServiceEvidence.objects.filter(contract=obj)]
        return Response(data)


class AuditDocumentDownloadView(APIView):
    permission_classes = [CanAccessAudit]

    def get(self, request, pk):
        from contracts.models import ContractDocument, ServiceEvidence
        from invoices.models import SupplierInvoice
        from requisitions.models import RequisitionAttachment, RequisitionPayment, SupplierQuoteAttachment
        from suppliers.models import SupplierDocument

        document_models = {
            "requisition": (RequisitionAttachment, "file", "original_name"),
            "quote": (SupplierQuoteAttachment, "file", "original_name"),
            "contract": (ContractDocument, "file", "title"),
            "service_evidence": (ServiceEvidence, "file", "title"),
            "supplier": (SupplierDocument, "file", "original_name"),
            "invoice": (SupplierInvoice, "document", "invoice_number"),
            "payment": (RequisitionPayment, "evidence", "evidence_original_name"),
        }
        requested_type = request.query_params.get("type")
        candidates = [(kind, *spec) for kind, spec in document_models.items()
                      if requested_type is None or requested_type == kind]
        for _, model, field, name_field in candidates:
            document = model.objects.filter(pk=pk).first()
            file = getattr(document, field, None) if document else None
            if file:
                filename = getattr(document, name_field, "") or file.name.rsplit("/", 1)[-1]
                return FileResponse(file.open("rb"), as_attachment=True, filename=filename)
        return Response({"detail": "Document not found."}, status=404)


class AuditFinancialRecordsView(APIView):
    permission_classes = [CanAccessAudit]

    def get(self, request, section="summary"):
        from configuration.models import BudgetAllocation, BudgetLine
        from invoices.models import SupplierInvoice
        from requisitions.models import PurchaseOrder, RequisitionPayment

        if section == "summary":
            return Response({
                "budget": BudgetAllocation.objects.aggregate(total=Sum("amount"))["total"] or 0,
                "committed": PurchaseOrder.objects.aggregate(total=Sum("total"))["total"] or 0,
                "invoiced": SupplierInvoice.objects.exclude(status="REJECTED").aggregate(total=Sum("amount"))["total"] or 0,
                "paid": RequisitionPayment.objects.aggregate(total=Sum("amount"))["total"] or 0,
            })
        models = {"orders": PurchaseOrder, "invoices": SupplierInvoice,
                  "payments": RequisitionPayment, "budgets": BudgetLine}
        model = models.get(section)
        if model is None:
            return Response({"detail": "Unknown financial record section."}, status=404)
        return Response({"results": [json_record(row) for row in model.objects.all()[:500]]})


#: Who may be named the manager responsible for an audit issue: people who
#: run a function (department and shop heads, procurement and contracts).
RESPONSIBLE_MANAGER_PERMISSIONS = (
    DEPARTMENT_HEAD_PERMISSION, SHOP_BUDGET_PERMISSION, PROCUREMENT_OFFICER_PERMISSION, CONTRACT_PERMISSION,
)


class AuditFormOptionsView(APIView):
    permission_classes = [CanAccessAudit]

    def get(self, request):
        owners = eligible_issue_owners().order_by("first_name", "last_name", "username")
        managers = owners.filter(
            Q(pk__in=users_with_permission(*RESPONSIBLE_MANAGER_PERMISSIONS).values("pk"))
            | Q(headed_department__isnull=False)
        ).distinct()
        return Response({
            "exception_types": ["budget", "procurement", "approval", "documentation", "delivery", "payment", "other"],
            "finding_areas": ["procurement", "finance", "approvals", "contracts", "suppliers", "records", "other"],
            "responsible_managers": [
                {"id": user.pk, "name": user.get_full_name() or user.get_username()} for user in managers
            ],
            "owners": [
                {
                    "id": user.pk,
                    "name": user.get_full_name() or user.get_username(),
                    "role": primary_role(user),
                }
                for user in owners
            ],
        })


class AuditFindingSerializer(serializers.ModelSerializer):
    evidence_files = serializers.SerializerMethodField()

    class Meta:
        model = AuditFinding
        fields = "__all__"
        read_only_fields = (
            "created_by", "created_at", "updated_at", "audit_log", "escalated_at",
            "follow_up_count", "replied_at", "closed_at", "closed_by",
        )

    def validate_status(self, value):
        current = self.instance.status if self.instance else AuditFinding.Status.AWAITING_REPLY
        if value != current:
            raise serializers.ValidationError("Use the audit issue workflow to change status.")
        return value

    def validate_responsible(self, value):
        if value is not None and not eligible_issue_owners().filter(pk=value.pk).exists():
            raise serializers.ValidationError("Choose an eligible internal owner.")
        return value

    def validate(self, attrs):
        if self.instance and self.instance.record_type:
            protected = {"responsible", "due_date", "severity", "record_type", "record_id", "record_reference"}
            if protected.intersection(attrs):
                raise serializers.ValidationError("Use the audit issue endpoint to update workflow fields.")
        elif self.instance is None and attrs.get("record_type"):
            raise serializers.ValidationError("Use the audit issue endpoint to raise a linked issue.")
        return attrs

    def get_evidence_files(self, obj):
        return [{"id": item.pk, "name": item.original_name,
                 "download": f"/api/audit/evidence/{item.pk}/download/"} for item in obj.evidence.all()]


class AuditExceptionSerializer(serializers.ModelSerializer):
    evidence_files = serializers.SerializerMethodField()

    class Meta:
        model = AuditException
        fields = "__all__"
        read_only_fields = ("created_by", "created_at", "updated_at")

    def get_evidence_files(self, obj):
        return [{"id": item.pk, "name": item.original_name,
                 "download": f"/api/audit/evidence/{item.pk}/download/"} for item in obj.evidence.all()]


class AuditFindingListCreateView(APIView):
    permission_classes = [CanAccessAudit]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        return Response(AuditFindingSerializer(AuditFinding.objects.all(), many=True).data)

    def post(self, request):
        serializer = AuditFindingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        finding = serializer.save(created_by=request.user)
        record_audit(action=AuditLog.Action.CREATE, module="audit", request=request, instance=finding,
                     details="Created audit finding.")
        return Response(AuditFindingSerializer(finding).data, status=status.HTTP_201_CREATED)


class AuditFindingDetailView(APIView):
    permission_classes = [CanAccessAudit]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request, pk):
        finding = get_object_or_404(AuditFinding, pk=pk)
        data = AuditFindingSerializer(finding).data
        data["exceptions"] = list(finding.exceptions.values("id", "exception_type", "severity", "status"))
        return Response(data)

    @transaction.atomic
    def patch(self, request, pk):
        finding = get_object_or_404(AuditFinding.objects.select_for_update(), pk=pk)
        serializer = AuditFindingSerializer(finding, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated = serializer.save()
        record_audit(action=AuditLog.Action.UPDATE, module="audit", request=request, instance=updated,
                     details="Updated audit finding.")
        return Response(serializer.data)


class AuditExceptionListCreateView(APIView):
    permission_classes = [CanAccessAudit]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        qs = AuditException.objects.all()
        if request.query_params.get("type"):
            qs = qs.filter(exception_type=request.query_params["type"])
        return Response(AuditExceptionSerializer(qs, many=True).data)

    def post(self, request):
        serializer = AuditExceptionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        exception = serializer.save(created_by=request.user)
        record_audit(action=AuditLog.Action.CREATE, module="audit", request=request, instance=exception,
                     details="Created audit exception.")
        return Response(AuditExceptionSerializer(exception).data, status=status.HTTP_201_CREATED)


class AuditExceptionDetailView(APIView):
    permission_classes = [CanAccessAudit]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request, pk):
        return Response(AuditExceptionSerializer(get_object_or_404(AuditException, pk=pk)).data)

    def patch(self, request, pk):
        exception = get_object_or_404(AuditException, pk=pk)
        serializer = AuditExceptionSerializer(exception, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated = serializer.save()
        record_audit(action=AuditLog.Action.UPDATE, module="audit", request=request, instance=updated,
                     details="Updated audit exception.")
        return Response(serializer.data)


class AuditEvidenceUploadView(APIView):
    permission_classes = [CanAccessAudit]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        from .models import AuditIssueReply

        owner_type = request.data.get("owner_type")
        owner_id = request.data.get("owner_id")
        owner_model = {
            "finding": AuditFinding,
            "exception": AuditException,
            "reply": AuditIssueReply,
        }.get(owner_type)
        if not owner_model:
            return Response({"owner_type": "Choose finding, reply or exception."}, status=400)
        owner = get_object_or_404(owner_model, pk=owner_id)
        upload = request.FILES.get("file")
        if upload is None:
            return Response({"file": "This file is required."}, status=400)
        evidence = AuditEvidence.objects.create(content_type=ContentType.objects.get_for_model(owner),
            object_id=owner.pk, file=upload, original_name=upload.name[:255], uploaded_by=request.user)
        record_audit(action=AuditLog.Action.CREATE, module="audit", request=request, instance=evidence,
                     details="Uploaded audit evidence.")
        return Response({"id": evidence.pk, "name": evidence.original_name}, status=201)


def _evidence_issue(evidence):
    from .models import AuditIssueReply

    if isinstance(evidence.content_object, AuditFinding):
        return evidence.content_object
    if isinstance(evidence.content_object, AuditIssueReply):
        return evidence.content_object.issue
    return None


class AuditEvidenceDownloadView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

    def get(self, request, pk):
        user = request.user
        evidence = get_object_or_404(AuditEvidence, pk=pk)
        if not (is_admin(user) or is_auditor(user)):
            issue = _evidence_issue(evidence)
            is_owner = issue is not None and issue.responsible_id == user.pk
            if not is_owner:
                if not (is_cfo(user) or is_board_member(user)):
                    return Response({"detail": "Auditor access is required."}, status=403)
                if issue is None or issue.escalated_at is None:
                    raise Http404("Not found.")
        return FileResponse(evidence.file.open("rb"), as_attachment=True, filename=evidence.original_name)
