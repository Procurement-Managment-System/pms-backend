from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.services import record_audit, snapshot
from core.permissions import AuditorReadOnly, CanAccessProcurement, IsNotStoreManager, IsNotSupplier, is_auditor
from departments.models import Department
from suppliers.models import Supplier
from .models import (
    Contract,
    ContractChange,
    ContractDocument,
    ContractMilestone,
    ServiceEvidence,
)
from .serializers import person
from .serializers import (
    ChangeSerializer,
    ContractSerializer,
    DocumentSerializer,
    EventSerializer,
    EvidenceSerializer,
    MilestoneSerializer,
)
from .services import extract_contract
from core.permissions import acts_as_admin, is_contract_officer, is_store_manager
from shared_auth.grants import (
    CFO_PERMISSION, CONTRACT_PERMISSION, PROCUREMENT_MANAGER_PERMISSION, SYSTEM_ADMIN_PERMISSION,
    has_any_pms_permission, users_with_permission,
)

#: Contract officers, the CFO and administrators work with contracts.
CONTRACT_ACCESS_PERMISSIONS = (SYSTEM_ADMIN_PERMISSION, CONTRACT_PERMISSION, CFO_PERMISSION)


def manages_all_contracts(user):
    """Contract officers, procurement, the CFO and administrators work on every contract."""
    if settings.PMS_OPEN_ACCESS:
        return True
    return bool(
        user and user.is_authenticated and user.is_active
        and has_any_pms_permission(user, *CONTRACT_ACCESS_PERMISSIONS, PROCUREMENT_MANAGER_PERMISSION)
    )


def visible_contracts(user, queryset=None):
    """The contracts ``user`` may open: every one, or those they are the contract officer of."""
    queryset = Contract.objects.all() if queryset is None else queryset
    if manages_all_contracts(user) or is_auditor(user):
        return queryset
    if not (user and user.is_authenticated):
        return queryset.none()
    return queryset.filter(contract_officer=user)


def contract_or_404(request, queryset, pk):
    return get_object_or_404(visible_contracts(request.user, queryset), pk=pk)


class ContractAccess(BasePermission):
    message = "Contract management access is required."

    def has_permission(self, request, view):
        if is_auditor(getattr(request, "user", None)):
            return request.method in ("GET", "HEAD", "OPTIONS")
        if settings.PMS_OPEN_ACCESS:
            return bool(
                IsNotSupplier().has_permission(request, view)
                and (
                    not request.user.is_authenticated
                    or not is_store_manager(request.user)
                )
            )
        user = request.user
        if not (
            user.is_authenticated
            and user.is_active
            and IsNotSupplier().has_permission(request, view)
            and IsNotStoreManager().has_permission(request, view)
        ):
            return False
        if manages_all_contracts(user):
            return True
        # Someone chosen as a contract's officer manages that contract (each view
        # limits them to it), but does not register contracts or set the template.
        if not user.assigned_contracts.exists():
            return False
        if isinstance(view, (ContractExtractView, ContractGenerateView)):
            return False
        if isinstance(view, ContractTemplateView) or (isinstance(view, ContractView) and not view.kwargs.get("pk")):
            return request.method in ("GET", "HEAD", "OPTIONS")
        return True


def actor(request):
    return request.user if request.user.is_authenticated else None


def event(contract, request, action, reason="", changes=None):
    contract.events.create(
        actor=actor(request), action=action, reason=reason, changes=changes or {}
    )
    record_audit(
        request=request,
        instance=contract,
        module="contracts",
        action=action.lower(),
        details=reason,
        changes=changes,
    )


def reason_from(request):
    reason = request.data.get("reason", "")
    if not isinstance(reason, str) or not reason.strip():
        raise serializers.ValidationError(
            {"reason": "Enter a reason for this decision."}
        )
    return reason.strip()


def notify(contract, title, message, also=()):
    from django.contrib.auth import get_user_model
    from notifications.services import notify_users

    recipients = list(users_with_permission(*CONTRACT_ACCESS_PERMISSIONS).distinct())
    for extra in (contract.contract_officer, *also):
        if extra is not None and all(user.pk != extra.pk for user in recipients):
            recipients.append(extra)
    notify_users(
        recipients,
        event="general",
        title=title,
        message=f"{contract.reference}: {message}",
        related=contract,
    )


def notify_officer(contract):
    from notifications.services import notify_users

    notify_users(
        [contract.contract_officer],
        event="general",
        title="You are the contract officer",
        message=f"{contract.reference}: you manage {contract.title}. Open Contracts to review it.",
        related=contract,
    )


def no_self_review(request, author_id):
    if not settings.PMS_OPEN_ACCESS and actor(request) and author_id == request.user.pk:
        raise serializers.ValidationError(
            "Another authorised person must review your submission."
        )


class ContractExtractView(APIView):
    permission_classes = [ContractAccess, AuditorReadOnly]

    def post(self, request):
        return Response(extract_contract(request.FILES.get("file")))


class ContractLookupView(APIView):
    permission_classes = [ContractAccess, AuditorReadOnly]

    def get(self, request, resource):
        if resource == "officers":
            return Response(contract_officer_choices())
        model = Supplier if resource == "suppliers" else Department
        return Response(list(model.objects.order_by("name").values("id", "name")))


def contract_officer_choices():
    """Active GreenHill staff who can be chosen to manage a contract."""
    from django.contrib.auth import get_user_model
    from shared_auth.grants import is_supplier_account

    people = get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
    return [
        {"id": user.pk, "name": person(user)}
        for user in people
        if not is_supplier_account(user) and not is_store_manager(user)
    ]


class ContractView(APIView):
    permission_classes = [ContractAccess, AuditorReadOnly]

    def get(self, request, pk=None):
        rows = Contract.objects.select_related(
            "supplier", "department", "created_by"
        ).annotate(
            pending_changes=Count(
                "change_requests",
                filter=Q(change_requests__status="PENDING"),
                distinct=True,
            ),
            pending_evidence=Count(
                "evidence", filter=Q(evidence__status="PENDING"), distinct=True
            ),
        )
        if pk is not None:
            obj = contract_or_404(request, rows, pk)
            return Response(
                {
                    **ContractSerializer(obj).data,
                    "events": EventSerializer(
                        obj.events.select_related("actor"), many=True
                    ).data,
                    "milestones": MilestoneSerializer(
                        obj.milestones.all(), many=True
                    ).data,
                    "documents": DocumentSerializer(
                        obj.documents.select_related("uploaded_by"),
                        many=True,
                        context={"request": request},
                    ).data,
                    "evidence": EvidenceSerializer(
                        obj.evidence.select_related("submitted_by", "reviewed_by"),
                        many=True,
                        context={"request": request},
                    ).data,
                    "change_requests": ChangeSerializer(
                        obj.change_requests.select_related("proposed_by"), many=True
                    ).data,
                }
            )
        # One database-backed register supplies all contract screens and summaries.
        return Response(ContractSerializer(visible_contracts(request.user, rows), many=True).data)

    @transaction.atomic
    def post(self, request):
        return self.create_contract(request, request.data)

    def create_contract(self, request, data):
        user = request.user
        if (user.is_authenticated
            and is_contract_officer(user)
            and not has_any_pms_permission(user, SYSTEM_ADMIN_PERMISSION, PROCUREMENT_MANAGER_PERMISSION)):
            raise PermissionDenied("Contracts must be registered by procurement.")
        serializer = ContractSerializer(data=data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        upload = request.FILES.get("file")
        document = None
        if upload:
            document = DocumentSerializer(
                data={"title": "Original agreement", "file": upload}
            )
            document.is_valid(raise_exception=True)
        if requisition := serializer.validated_data.get("requisition"):
            requisition = type(requisition).objects.select_for_update().get(pk=requisition.pk)
            if Contract.objects.filter(requisition=requisition).exists():
                raise serializers.ValidationError({"requisition": "A contract already exists for this request."})
            serializer.validate_service_requisition(serializer.validated_data, requisition)
        contract = serializer.save(created_by=actor(request))
        if document:
            document.save(contract=contract, uploaded_by=actor(request))
        event(contract, request, "CREATED")
        if contract.contract_officer_id:
            notify_officer(contract)
        return Response(ContractSerializer(contract).data, status=201)

    @transaction.atomic
    def patch(self, request, pk):
        contract = contract_or_404(request, Contract.objects.select_for_update(), pk)
        # Procurement can hand a contract to another officer at any stage before it ends.
        only_officer = set(request.data) <= {"contract_officer", "reason"} and "contract_officer" in request.data
        open_statuses = {Contract.Status.DRAFT, Contract.Status.RETURNED}
        if only_officer:
            open_statuses |= {Contract.Status.PENDING, Contract.Status.APPROVED}
        if contract.status not in open_statuses:
            raise serializers.ValidationError(
                "Only drafts and returned contracts can be edited. Propose a variation for an approved contract."
            )
        reason = reason_from(request)
        if "contract_officer" in request.data and not manages_all_contracts(request.user):
            raise PermissionDenied("Only procurement can change who the contract officer is.")
        before = snapshot(contract)
        previous_officer = contract.contract_officer_id
        serializer = ContractSerializer(contract, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        if contract.contract_officer_id and contract.contract_officer_id != previous_officer:
            notify_officer(contract)
        event(
            contract,
            request,
            "EDITED",
            reason,
            {"before": before, "after": snapshot(contract)},
        )
        return Response(serializer.data)


class ContractGenerateView(ContractView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    http_method_names = ["get", "post", "options"]

    def get(self, request, requisition_id):
        """Download the awarded draft before uploading a signed copy. Never save it."""
        from django.http import HttpResponse
        from requisitions.models import Requisition
        from requisitions.orders import _check_order_access
        from .services import service_contract_draft_data
        from .templates import DOCX, export_contract

        requisition = get_object_or_404(Requisition, pk=requisition_id)
        _check_order_access(request, requisition)
        data = service_contract_draft_data(requisition, {})
        draft = Contract(
            requisition=requisition, department=requisition.department, supplier_id=data["supplier"],
            kind=data["kind"], value=data["value"], title=data["title"], description=data["description"],
        )
        fields = {"supplier": draft.supplier, "department": draft.department,
                  "kind": draft.kind, "value": draft.value}
        ContractSerializer(context={"request": request}).validate_service_requisition(fields, requisition)
        draft.service_lines = fields["service_lines"]
        draft.winning_quote = fields.get("winning_quote")
        draft.award = fields.get("award")
        content, _ = export_contract(draft)
        response = HttpResponse(content, content_type=DOCX)
        response["Content-Disposition"] = f'attachment; filename="Contract-REQ-{requisition.pk}.docx"'
        return response

    @transaction.atomic
    def post(self, request, requisition_id):
        from requisitions.models import Requisition
        from requisitions.orders import _check_order_access
        from .services import service_contract_draft_data

        requisition = get_object_or_404(Requisition.objects.select_for_update(), pk=requisition_id)
        _check_order_access(request, requisition)
        return self.create_contract(request, service_contract_draft_data(requisition, request.data))


class ContractActionView(APIView):
    permission_classes = [ContractAccess, AuditorReadOnly]

    @transaction.atomic
    def post(self, request, pk):
        obj = contract_or_404(request, Contract.objects.select_for_update(), pk)
        action = request.data.get("action")
        transitions = {
            "SUBMIT": ({"DRAFT", "RETURNED"}, "PENDING"),
            "APPROVE": ({"PENDING"}, "APPROVED"),
            "RETURN": ({"PENDING"}, "RETURNED"),
            "REJECT": ({"PENDING"}, "REJECTED"),
            "CLOSE": ({"APPROVED"}, "CLOSED"),
        }
        if action not in transitions or obj.status not in transitions[action][0]:
            raise serializers.ValidationError(
                "This action is not available for the current contract status."
            )
        reason = reason_from(request)
        if action in {"APPROVE", "RETURN", "REJECT"}:
            no_self_review(request, obj.created_by_id)
        if action == "APPROVE" and obj.requisition_id:
            requisition = type(obj.requisition).objects.select_for_update().get(pk=obj.requisition_id)
            ContractSerializer(obj).validate_service_requisition({}, requisition)
        if action == "SUBMIT" and not obj.documents.exists():
            raise serializers.ValidationError(
                "Upload the contract document before sending for approval."
            )
        if action == "CLOSE" and obj.requisition_id:
            milestones = list(obj.milestones.all())
            if not milestones or any(m.amount is None or m.amount <= 0 for m in milestones) or sum(m.amount for m in milestones) != obj.value:
                raise serializers.ValidationError("Milestone amounts must add up to the contract value.")
            if any(not m.evidence.filter(status="APPROVED").exists() for m in milestones):
                raise serializers.ValidationError("Every milestone requires approved evidence before closing.")
        if action == "CLOSE" and (
            obj.milestones.filter(completed_at__isnull=True).exists()
            or obj.evidence.filter(status="PENDING").exists()
        ):
            raise serializers.ValidationError(
                "Complete outstanding milestones and review pending evidence before closing."
            )
        before = obj.status
        obj.status = transitions[action][1]
        obj.save(update_fields=["status", "updated_at"])
        event(
            obj, request, action, reason, {"status": {"from": before, "to": obj.status}}
        )
        notify(obj, "Contract update", f"{action.title()}: {reason}")
        if action == "APPROVE":
            from .supplier import tell_supplier_contract_approved

            contract_id = obj.pk
            transaction.on_commit(lambda: tell_supplier_contract_approved(contract_id), robust=True)
        if action == "CLOSE" and obj.requisition_id:
            from requisitions.models import PurchaseOrder, Requisition
            from requisitions.services import receive_requisition

            if obj.requisition.request_type == Requisition.RequestType.MIXED:
                from stores.services import record_delivery_for_received_po

                order = PurchaseOrder.objects.select_for_update().filter(
                    requisition_id=obj.requisition_id,
                ).first()
                if order and order.receiving_status == PurchaseOrder.ReceivingStatus.RECEIVED:
                    record_delivery_for_received_po(order, actor(request))
            else:
                requisition = Requisition.objects.select_for_update().get(pk=obj.requisition_id)
                if requisition.status == Requisition.Status.APPROVED:
                    from deliveries.services import record_delivery

                    receive_requisition(requisition, notify_requester=False)
                    record_delivery(requisition, recorded_by=actor(request), notes=f"Service contract {obj.reference} completed.")
        return Response(ContractSerializer(obj).data)


class ContractResourceView(APIView):
    permission_classes = [ContractAccess, AuditorReadOnly]
    resources = {
        "documents": (ContractDocument, DocumentSerializer),
        "milestones": (ContractMilestone, MilestoneSerializer),
        "evidence": (ServiceEvidence, EvidenceSerializer),
        "changes": (ContractChange, ChangeSerializer),
    }

    @transaction.atomic
    def post(self, request, pk, resource):
        contract = contract_or_404(request, Contract.objects.select_for_update(), pk)
        if resource not in self.resources:
            raise serializers.ValidationError("Unknown contract resource.")
        if contract.status in {"REJECTED", "TERMINATED", "CLOSED"}:
            raise serializers.ValidationError("This contract is closed to new records.")
        if resource in {"evidence", "changes"} and contract.status != "APPROVED":
            raise serializers.ValidationError("The contract must be approved first.")
        serializer = self.resources[resource][1](
            data=request.data, context={"request": request, "contract": contract}
        )
        serializer.is_valid(raise_exception=True)
        extra = (
            {"uploaded_by": actor(request)}
            if resource == "documents"
            else (
                {"submitted_by": actor(request)}
                if resource == "evidence"
                else {"proposed_by": actor(request)} if resource == "changes" else {}
            )
        )
        if resource == "milestones":
            check_milestone_total(contract, serializer.validated_data.get("amount"))
        if (
            resource == "milestones"
            and not contract.start_date
            <= serializer.validated_data["due_date"]
            <= contract.end_date
        ):
            raise serializers.ValidationError(
                {"due_date": "Milestone must fall within the contract period."}
            )
        record = serializer.save(contract=contract, **extra)
        event(
            contract,
            request,
            f"{resource.upper()}_ADDED",
            changes={
                "id": record.pk,
                **{
                    key: str(value)
                    for key, value in serializer.validated_data.items()
                    if key not in {"file"}
                },
            },
        )
        return Response(serializer.data, status=201)


def check_milestone_total(contract, amount, excluding=None):
    """Milestone amounts may not add up to more than the contract value."""
    others = contract.milestones.exclude(pk=excluding).exclude(amount__isnull=True)
    total = sum((m.amount for m in others), 0) + (amount or 0)
    if total > contract.value:
        raise serializers.ValidationError(
            {"amount": f"Milestones would total UGX {total:,.0f}, more than the contract value of UGX {contract.value:,.0f}."}
        )


class MilestoneView(APIView):
    """Change or remove a milestone.

    Before approval (draft or returned) every milestone can change. Once approved,
    only a milestone not yet completed and without evidence can, and none is removed.
    """

    permission_classes = [ContractAccess, AuditorReadOnly]

    def _milestone(self, request, pk, item_id):
        contract = contract_or_404(request, Contract.objects.select_for_update(), pk)
        milestone = get_object_or_404(contract.milestones.select_for_update(), pk=item_id)
        return contract, milestone

    @transaction.atomic
    def patch(self, request, pk, item_id):
        contract, milestone = self._milestone(request, pk, item_id)
        if contract.status not in {"DRAFT", "RETURNED", "APPROVED"}:
            raise serializers.ValidationError("Milestones can no longer change on this contract.")
        if contract.status == "APPROVED" and (milestone.completed_at or milestone.evidence.exists()):
            raise serializers.ValidationError("This milestone is complete or has evidence, so it can no longer change.")
        serializer = MilestoneSerializer(milestone, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        due = serializer.validated_data.get("due_date", milestone.due_date)
        if not contract.start_date <= due <= contract.end_date:
            raise serializers.ValidationError({"due_date": "Milestone must fall within the contract period."})
        check_milestone_total(contract, serializer.validated_data.get("amount", milestone.amount), excluding=milestone.pk)
        before = MilestoneSerializer(milestone).data
        serializer.save()
        event(contract, request, "MILESTONE_EDITED", request.data.get("reason", "") if isinstance(request.data.get("reason", ""), str) else "",
              {"id": milestone.pk, "before": {k: str(v) for k, v in before.items()},
               "after": {k: str(v) for k, v in serializer.data.items()}})
        return Response(serializer.data)

    @transaction.atomic
    def delete(self, request, pk, item_id):
        contract, milestone = self._milestone(request, pk, item_id)
        if contract.status not in {"DRAFT", "RETURNED"}:
            raise serializers.ValidationError("Milestones can only be removed before the contract is approved.")
        if milestone.evidence.exists() or milestone.completed_at:
            raise serializers.ValidationError("This milestone has evidence, so it cannot be removed.")
        details = {"id": milestone.pk, "title": milestone.title, "amount": str(milestone.amount)}
        milestone.delete()
        event(contract, request, "MILESTONE_REMOVED", changes=details)
        return Response(status=204)


class ResourceActionView(APIView):
    permission_classes = [ContractAccess, AuditorReadOnly]

    @transaction.atomic
    def post(self, request, pk, resource, item_id):
        contract = contract_or_404(request, Contract.objects.select_for_update(), pk)
        if contract.status != "APPROVED":
            raise serializers.ValidationError(
                "This action requires an approved contract."
            )
        reason = reason_from(request)
        if resource == "milestones":
            obj = get_object_or_404(
                ContractMilestone.objects.select_for_update(),
                pk=item_id,
                contract=contract,
            )
            if obj.completed_at:
                raise serializers.ValidationError("This milestone is already complete.")
            obj.completed_at = timezone.now()
            obj.completion_notes = reason
            obj.save()
            event(
                contract, request, "MILESTONE_COMPLETED", reason, {"milestone": obj.pk}
            )
            return Response(MilestoneSerializer(obj).data)
        model, serializer = (
            (ServiceEvidence, EvidenceSerializer)
            if resource == "evidence"
            else (
                (ContractChange, ChangeSerializer)
                if resource == "changes"
                else (None, None)
            )
        )
        if model is None:
            raise serializers.ValidationError("Unknown review type.")
        obj = get_object_or_404(
            model.objects.select_for_update(), pk=item_id, contract=contract
        )
        decision = request.data.get("decision")
        if obj.status != "PENDING" or decision not in {
            "APPROVED",
            "REJECTED",
            "RETURNED",
        }:
            raise serializers.ValidationError(
                "Choose a valid decision for a pending record."
            )
        no_self_review(
            request,
            obj.submitted_by_id if resource == "evidence" else obj.proposed_by_id,
        )
        obj.status = decision
        obj.reviewed_by = actor(request)
        obj.reviewed_at = timezone.now()
        if resource == "evidence":
            obj.reason = reason
        else:
            obj.decision_reason = reason
            if decision == "APPROVED":
                before = snapshot(contract)
                if obj.kind == "TERMINATION":
                    contract.status = "TERMINATED"
                else:
                    if obj.proposed_end_date:
                        contract.end_date = obj.proposed_end_date
                    if obj.proposed_value is not None:
                        contract.value = obj.proposed_value
                contract.save()
                event(
                    contract,
                    request,
                    "CONTRACT_CHANGED",
                    reason,
                    {"before": before, "after": snapshot(contract)},
                )
        obj.save()
        event(
            contract,
            request,
            f"{resource.upper()}_{decision}",
            reason,
            {"record": obj.pk},
        )
        notify(
            contract,
            "Contract review recorded",
            f"{resource.title()} {decision.lower()}: {reason}",
        )
        return Response(serializer(obj).data)


class ContractFileView(APIView):
    permission_classes = [ContractAccess, AuditorReadOnly]

    def get(self, request, pk, resource, item_id):
        model = ContractDocument if resource == "documents" else ServiceEvidence
        if resource not in {"documents", "evidence"}:
            from rest_framework.exceptions import NotFound

            raise NotFound()
        contract_or_404(request, Contract.objects.all(), pk)
        obj = get_object_or_404(model, pk=item_id, contract_id=pk)
        return FileResponse(
            obj.file.open("rb"),
            as_attachment=True,
            filename=obj.file.name.rsplit("/", 1)[-1],
        )




class ContractTemplateView(APIView):
    """GreenHill's Word contract template: see it, or upload a new one (UAT 22 Dec)."""

    permission_classes = [ContractAccess, AuditorReadOnly]

    def get(self, request):
        from .models import ContractTemplate
        from .templates import PLACEHOLDERS
        current = ContractTemplate.objects.filter(is_active=True).select_related("uploaded_by").first()
        return Response({
            "template": None if current is None else {
                "id": current.pk, "name": current.name, "placeholders": current.placeholders,
                "uploaded_at": current.uploaded_at,
                "uploaded_by_name": (current.uploaded_by.get_full_name() or current.uploaded_by.get_username())
                if current.uploaded_by else None,
            },
            "placeholders": [{"name": name, "description": text} for name, text in PLACEHOLDERS.items()],
        })

    @transaction.atomic
    def post(self, request):
        from django.core.files.base import ContentFile
        from rest_framework.exceptions import ValidationError
        from .models import ContractTemplate
        from .templates import validate_template
        upload = request.FILES.get("file")
        if upload is None:
            raise ValidationError({"file": "Choose the Word (.docx) contract template."})
        data = upload.read()
        try:
            placeholders = validate_template(data)
        except ValueError as exc:
            raise ValidationError({"file": str(exc)})
        if not placeholders:
            raise ValidationError({"file": "The template has no placeholders, such as {{supplier_name}}, to fill."})
        ContractTemplate.objects.filter(is_active=True).update(is_active=False)
        name = (request.data.get("name") or upload.name).strip()[:200]
        template = ContractTemplate(name=name, placeholders=placeholders, uploaded_by=actor(request))
        template.file.save(upload.name.rsplit("/", 1)[-1], ContentFile(data), save=False)
        template.save()
        record_audit(request=request, instance=template, module="contracts", action="configure",
                     details=f"Contract template {name} uploaded.")
        return Response({"id": template.pk, "name": template.name, "placeholders": placeholders}, status=201)


class ContractExportView(APIView):
    """The contract filled into GreenHill's template, as Word, to review before dispatch."""

    permission_classes = [ContractAccess, AuditorReadOnly]

    def get(self, request, pk):
        from django.http import HttpResponse
        from .templates import DOCX, export_contract
        contract = contract_or_404(request, Contract.objects.select_related(
            "supplier", "department", "requisition__school", "requisition__shop", "award"), pk)
        content, template = export_contract(contract)
        event(contract, request, "EXPORTED",
              f"Exported with {'template ' + template.name if template else 'the default GreenHill contract'}.")
        response = HttpResponse(content, content_type=DOCX)
        response["Content-Disposition"] = f'attachment; filename="{contract.reference}.docx"'
        return response
