"""Auditor issues: raise, reply, follow up, close and escalate."""

from datetime import date

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import serializers, status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from configuration.services import organisation_today
from core.permissions import (
    BOARD_ROLE_PATTERN,
    CFO_ROLE_PATTERN,
    IsActiveUser,
    IsInternalUser,
    IsNotStoreManager,
    is_admin,
    is_auditor,
    is_board_member,
    is_cfo,
)
from notifications.models import NotificationEvent
from notifications.services import notify_user, notify_users

from .models import AuditEvidence, AuditFinding, AuditIssueReply, AuditLog
from .serializers import AuditLogSerializer
from .services import eligible_issue_owners, primary_role, record_audit


def _is_auditor_or_admin(user):
    return is_admin(user) or is_auditor(user)


def _is_observer(user):
    return is_cfo(user) or is_board_member(user)


def _visible_issues(user):
    queryset = AuditFinding.objects.select_related("responsible", "created_by")
    if _is_auditor_or_admin(user):
        return queryset
    visible = Q(responsible=user)
    if _is_observer(user):
        visible |= Q(escalated_at__isnull=False)
    return queryset.filter(visible)


def _parse_due_date(value):
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return parse_date(str(value))
    except ValueError:
        return None


def _resolve_owner(value):
    try:
        owner_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1).run_validation(value)
    except serializers.ValidationError:
        return None
    return eligible_issue_owners().filter(pk=owner_id).first()


def _record_error():
    return Response(
        {"record": "Record not found."}, status=status.HTTP_400_BAD_REQUEST
    )


def _record_models():
    from invoices.models import SupplierInvoice
    from requisitions.models import PurchaseOrder, Requisition, RequisitionPayment, Solicitation, SupplierQuote
    from stores.models import GoodsReceipt

    return {
        "requisition": Requisition,
        "rfq": Solicitation,
        "quote": SupplierQuote,
        "purchase_order": PurchaseOrder,
        "goods_receipt": GoodsReceipt,
        "invoice": SupplierInvoice,
        "payment": RequisitionPayment,
        "audit_event": AuditLog,
    }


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


def _resolve_record(data):
    """Return ``(record_type, record_id, reference, audit_log)`` or an error."""

    audit_log_id = data.get("audit_log_id") or data.get("audit_log")
    audit_log = None
    if audit_log_id:
        audit_log = AuditLog.objects.filter(pk=audit_log_id).first()
        if audit_log is None:
            return None, None, None, None, _record_error()

    record_type = str(data.get("record_type") or "").strip()
    record_id = str(data.get("record_id") or "").strip()
    if not record_type:
        if audit_log is None:
            return None, None, None, None, _record_error()
        return (
            AuditFinding.RecordType.AUDIT_EVENT,
            str(audit_log.pk),
            _reference_for("audit_event", audit_log),
            audit_log,
            None,
        )
    model = _record_models().get(record_type)
    if model is None or not record_id:
        return None, None, None, None, _record_error()
    try:
        record = model.objects.get(pk=record_id)
    except (model.DoesNotExist, ValueError):
        return None, None, None, None, _record_error()
    return record_type, str(record.pk), _reference_for(record_type, record), audit_log, None


def _evidence_files(request):
    return list(request.FILES.getlist("evidence_files")) + list(
        request.FILES.getlist("evidence_files[]")
    )


def _save_evidence(owner, files, user):
    if not files:
        return
    content_type = ContentType.objects.get_for_model(owner)
    for upload in files:
        AuditEvidence.objects.create(
            content_type=content_type,
            object_id=owner.pk,
            file=upload,
            original_name=upload.name[:255],
            uploaded_by=user,
        )


def _evidence_data(owner):
    return [
        {
            "id": item.pk,
            "name": item.original_name,
            "uploaded_at": item.uploaded_at.isoformat(),
            "download_url": f"/api/audit/evidence/{item.pk}/download/",
        }
        for item in owner.evidence.all()
    ]


def _owner_data(user):
    if user is None:
        return None
    return {
        "id": user.pk,
        "name": user.get_full_name() or user.get_username(),
        "role": primary_role(user),
    }


def _issue_item(issue):
    today = organisation_today()
    return {
        "id": issue.pk,
        "reference": issue.reference,
        "title": issue.title,
        "severity": issue.severity,
        "status": issue.status,
        "record_type": issue.record_type,
        "record_id": issue.record_id,
        "record_reference": issue.record_reference,
        "owner": _owner_data(issue.responsible),
        "due_date": issue.due_date.isoformat() if issue.due_date else None,
        "overdue": bool(
            issue.status == AuditFinding.Status.AWAITING_REPLY
            and issue.due_date
            and issue.due_date < today
        ),
        "escalated": issue.escalated_at is not None,
        "follow_up_count": issue.follow_up_count,
        "replied_at": issue.replied_at.isoformat() if issue.replied_at else None,
        "escalated_at": issue.escalated_at.isoformat() if issue.escalated_at else None,
    }


def _permissions(issue, user):
    editor = _is_auditor_or_admin(user)
    return {
        "edit": bool(editor and issue.status != AuditFinding.Status.CLOSED),
        "reply": bool(
            issue.responsible_id == user.pk
            and issue.status == AuditFinding.Status.AWAITING_REPLY
        ),
        "follow_up": bool(editor and issue.status == AuditFinding.Status.TO_REVIEW),
        "close": bool(editor and issue.status == AuditFinding.Status.TO_REVIEW),
    }


def _reply_data(reply):
    return {
        "id": reply.pk,
        "kind": reply.kind,
        "message": reply.message,
        "author": _owner_data(reply.author),
        "created_at": reply.created_at.isoformat(),
        "evidence": _evidence_data(reply),
    }


def _detail(issue, user):
    data = _issue_item(issue)
    data.update({
        "area": issue.area,
        "description": issue.description,
        "recommendation": issue.recommendation,
        "created_at": issue.created_at.isoformat(),
        "created_by": _owner_data(issue.created_by),
        "replies": [_reply_data(reply) for reply in issue.replies.select_related("author")],
        "evidence": _evidence_data(issue),
        "timeline": AuditLogSerializer(
            AuditLog.objects.select_related("actor").filter(
                object_type="audit.AuditFinding", object_id=str(issue.pk)
            ).order_by("created_at", "pk"),
            many=True,
        ).data,
        "permissions": _permissions(issue, user),
    })
    return data


def _deduplication_key(issue, event, action_id):
    return f"audit-issue-{issue.pk}-{event}-{action_id}"


def _notify(issue, user, event, title, message, action_id):
    if user is None:
        return
    notify_user(
        user,
        event=event,
        title=title,
        message=message,
        related=issue,
        deduplication_key=_deduplication_key(issue, event, action_id),
    )


def _escalation_recipients():
    User = get_user_model()
    return list(
        User.objects.filter(is_active=True)
        .filter(
            Q(groups__name__iregex=CFO_ROLE_PATTERN)
            | Q(groups__name__iregex=BOARD_ROLE_PATTERN)
        )
        .distinct()
    )


def _escalate(issue):
    if issue.severity != AuditFinding.Severity.CRITICAL or issue.escalated_at is not None:
        return False
    issue.escalated_at = timezone.now()
    issue.save(update_fields=["escalated_at", "updated_at"])
    owner = issue.responsible
    owner_name = (
        (owner.get_full_name() or owner.get_username()) if owner is not None else "Unassigned"
    )
    due = issue.due_date.isoformat() if issue.due_date else "no due date"
    recipients = _escalation_recipients()
    notify_users(
        recipients,
        event=NotificationEvent.AUDIT_ISSUE_ESCALATED,
        title="Critical audit issue",
        message=f"{issue.reference} · {issue.title} · Owner: {owner_name} · Due {due}",
        related=issue,
        deduplication_key=_deduplication_key(issue, NotificationEvent.AUDIT_ISSUE_ESCALATED, "escalated"),
    )
    return True


def _notify_owner_assigned(issue, action_id):
    _notify(
        issue,
        issue.responsible,
        NotificationEvent.AUDIT_ISSUE_ASSIGNED,
        "Audit issue assigned",
        f"{issue.reference} · {issue.title}",
        action_id,
    )


class AuditIssueView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]


class AuditIssueListCreateView(AuditIssueView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        user = request.user
        queryset = _visible_issues(user)

        severity = request.query_params.get("severity")
        if severity:
            queryset = queryset.filter(severity=severity)
        search = request.query_params.get("search", "").strip()
        if search:
            query = Q(title__icontains=search) | Q(record_reference__icontains=search)
            if search.upper().startswith("ISS-"):
                digits = search[4:]
                if digits.isdigit() and len(digits) <= 18:
                    query |= Q(pk=int(digits))
            queryset = queryset.filter(query)

        counts = {
            stage: queryset.filter(status=stage).count()
            for stage in (
                AuditFinding.Status.TO_REVIEW,
                AuditFinding.Status.AWAITING_REPLY,
                AuditFinding.Status.CLOSED,
            )
        }

        stage = request.query_params.get("stage")
        if stage:
            queryset = queryset.filter(status=stage)

        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(
            queryset.order_by("-created_at", "-pk"), request, view=self
        )
        response = paginator.get_paginated_response(
            [_issue_item(issue) for issue in page]
        )
        response.data["counts"] = counts
        return response

    @transaction.atomic
    def post(self, request):
        user = request.user
        if not _is_auditor_or_admin(user):
            return Response(
                {"detail": "Auditor access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )

        title = str(request.data.get("title") or "").strip()
        description = str(request.data.get("description") or "").strip()
        severity = str(request.data.get("severity") or AuditFinding.Severity.MEDIUM)
        recommendation = str(request.data.get("recommendation") or "").strip()
        area = str(request.data.get("area") or "other").strip() or "other"
        errors = {}
        if not title:
            errors["title"] = "This field is required."
        if not description:
            errors["description"] = "This field is required."
        if severity not in AuditFinding.Severity.values:
            errors["severity"] = "Choose a valid severity."
        owner_id = request.data.get("owner_id") or request.data.get("responsible")
        owner = None
        if not owner_id:
            errors["owner_id"] = "Choose an owner."
        else:
            owner = _resolve_owner(owner_id)
            if owner is None:
                errors["owner_id"] = "Choose an eligible internal owner."
        due_date = _parse_due_date(request.data.get("due_date"))
        if request.data.get("due_date") and due_date is None:
            errors["due_date"] = "Use YYYY-MM-DD."
        elif due_date is None or due_date < organisation_today():
            errors["due_date"] = "Choose today or a later date."
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        record_type, record_id, reference, audit_log, error = _resolve_record(request.data)
        if error is not None:
            return error

        issue = AuditFinding.objects.create(
            title=title,
            description=description,
            recommendation=recommendation,
            area=area,
            severity=severity,
            status=AuditFinding.Status.AWAITING_REPLY,
            responsible=owner,
            due_date=due_date,
            record_type=record_type or "",
            record_id=record_id or "",
            record_reference=reference or "",
            audit_log=audit_log,
            created_by=user,
        )
        _save_evidence(issue, _evidence_files(request), user)
        action = record_audit(
            action=AuditLog.Action.CREATE,
            module="audit",
            request=request,
            instance=issue,
            details=f"Raised audit issue {issue.reference}.",
        )
        _notify_owner_assigned(issue, action.pk)
        _escalate(issue)
        return Response(_detail(issue, user), status=status.HTTP_201_CREATED)


class AuditIssueDetailView(AuditIssueView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request, pk):
        issue = get_object_or_404(_visible_issues(request.user), pk=pk)
        return Response(_detail(issue, request.user))

    @transaction.atomic
    def patch(self, request, pk):
        user = request.user
        if not _is_auditor_or_admin(user):
            return Response(
                {"detail": "Auditor access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        issue = get_object_or_404(AuditFinding.objects.select_for_update(), pk=pk)
        if issue.status == AuditFinding.Status.CLOSED:
            return Response(
                {"status": "This issue is closed."},
                status=status.HTTP_409_CONFLICT,
            )

        errors = {}
        fields = []
        changes = {}
        if "title" in request.data:
            title = str(request.data.get("title") or "").strip()
            if not title:
                errors["title"] = "This field is required."
            else:
                changes["title"] = {"from": issue.title, "to": title}
                issue.title = title
                fields.append("title")
        if "description" in request.data:
            description = str(request.data.get("description") or "").strip()
            if not description:
                errors["description"] = "This field is required."
            else:
                issue.description = description
                fields.append("description")
        if "recommendation" in request.data:
            issue.recommendation = str(request.data.get("recommendation") or "").strip()
            fields.append("recommendation")
        if "area" in request.data:
            issue.area = str(request.data.get("area") or "other").strip() or "other"
            fields.append("area")
        if "severity" in request.data:
            severity = str(request.data.get("severity") or "")
            if severity not in AuditFinding.Severity.values:
                errors["severity"] = "Choose a valid severity."
            else:
                changes["severity"] = {"from": issue.severity, "to": severity}
                issue.severity = severity
                fields.append("severity")
        new_owner = None
        owner_changed = False
        if "owner_id" in request.data or "responsible" in request.data:
            owner_id = request.data.get("owner_id") or request.data.get("responsible")
            new_owner = _resolve_owner(owner_id)
            if new_owner is None:
                errors["owner_id"] = "Choose an eligible internal owner."
            elif new_owner.pk != issue.responsible_id:
                owner_changed = True
                issue.responsible = new_owner
                fields.append("responsible")
        if "due_date" in request.data:
            raw_due = request.data.get("due_date")
            due_date = _parse_due_date(raw_due) if raw_due else None
            if raw_due and due_date is None:
                errors["due_date"] = "Use YYYY-MM-DD."
            elif due_date is None or due_date < organisation_today():
                errors["due_date"] = "Choose today or a later date."
            else:
                issue.due_date = due_date
                fields.append("due_date")
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        if fields:
            fields.append("updated_at")
            issue.save(update_fields=fields)
        action = record_audit(
            action=AuditLog.Action.UPDATE,
            module="audit",
            request=request,
            instance=issue,
            details=f"Updated audit issue {issue.reference}.",
            changes=changes,
        )
        if owner_changed:
            _notify_owner_assigned(issue, action.pk)
        _escalate(issue)
        return Response(_detail(issue, user))


class AuditIssueReplyView(AuditIssueView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    @transaction.atomic
    def post(self, request, pk):
        user = request.user
        issue = get_object_or_404(AuditFinding.objects.select_for_update(), pk=pk)
        if issue.responsible_id != user.pk:
            return Response(
                {"detail": "Only the owner can reply to this issue."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if issue.status != AuditFinding.Status.AWAITING_REPLY:
            return Response(
                {"status": f"This issue is {issue.status}."},
                status=status.HTTP_409_CONFLICT,
            )
        message = str(request.data.get("message") or "").strip()
        if len(message) < 10:
            return Response(
                {"message": "Enter at least 10 characters."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        reply = AuditIssueReply.objects.create(
            issue=issue,
            author=user,
            kind=AuditIssueReply.Kind.OWNER_REPLY,
            message=message,
        )
        _save_evidence(reply, _evidence_files(request), user)
        issue.status = AuditFinding.Status.TO_REVIEW
        issue.replied_at = timezone.now()
        issue.save(update_fields=["status", "replied_at", "updated_at"])
        record_audit(
            action=AuditLog.Action.UPDATE,
            module="audit",
            request=request,
            instance=issue,
            details=f"Owner replied to audit issue {issue.reference}.",
        )
        _notify(
            issue,
            issue.created_by,
            NotificationEvent.AUDIT_ISSUE_REPLIED,
            "Audit issue reply received",
            f"{issue.reference} · {issue.title}",
            reply.pk,
        )
        return Response(_detail(issue, user))


class AuditIssueFollowUpView(AuditIssueView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    @transaction.atomic
    def post(self, request, pk):
        user = request.user
        if not _is_auditor_or_admin(user):
            return Response(
                {"detail": "Auditor access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        issue = get_object_or_404(AuditFinding.objects.select_for_update(), pk=pk)
        if issue.status != AuditFinding.Status.TO_REVIEW:
            return Response(
                {"status": f"This issue is {issue.status}."},
                status=status.HTTP_409_CONFLICT,
            )
        message = str(request.data.get("message") or "").strip()
        errors = {}
        if not message:
            errors["message"] = "This field is required."
        due_date = _parse_due_date(request.data.get("due_date"))
        if request.data.get("due_date") and due_date is None:
            errors["due_date"] = "Use YYYY-MM-DD."
        elif due_date is None:
            errors["due_date"] = "Choose today or a later date."
        elif due_date < organisation_today():
            errors["due_date"] = "Choose today or a later date."
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        reply = AuditIssueReply.objects.create(
            issue=issue,
            author=user,
            kind=AuditIssueReply.Kind.FOLLOW_UP_REQUEST,
            message=message,
        )
        _save_evidence(reply, _evidence_files(request), user)
        issue.status = AuditFinding.Status.AWAITING_REPLY
        issue.follow_up_count += 1
        issue.due_date = due_date
        issue.save(
            update_fields=["status", "follow_up_count", "due_date", "updated_at"]
        )
        record_audit(
            action=AuditLog.Action.UPDATE,
            module="audit",
            request=request,
            instance=issue,
            details=f"Follow-up requested for audit issue {issue.reference}.",
        )
        _notify(
            issue,
            issue.responsible,
            NotificationEvent.AUDIT_ISSUE_FOLLOW_UP,
            "Audit issue follow-up",
            f"{issue.reference} · {issue.title}",
            reply.pk,
        )
        return Response(_detail(issue, user))


class AuditIssueCloseView(AuditIssueView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    @transaction.atomic
    def post(self, request, pk):
        user = request.user
        if not _is_auditor_or_admin(user):
            return Response(
                {"detail": "Auditor access is required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        issue = get_object_or_404(AuditFinding.objects.select_for_update(), pk=pk)
        if issue.status != AuditFinding.Status.TO_REVIEW:
            return Response(
                {"status": f"This issue is {issue.status}."},
                status=status.HTTP_409_CONFLICT,
            )
        files = _evidence_files(request)
        has_evidence = (
            issue.evidence.exists()
            or AuditEvidence.objects.filter(
                content_type=ContentType.objects.get_for_model(AuditIssueReply),
                object_id__in=issue.replies.values_list("pk", flat=True),
            ).exists()
        )
        if not files and not has_evidence:
            return Response(
                {"evidence": "Attach evidence before closing."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        message = str(request.data.get("message") or "").strip()
        if message:
            reply = AuditIssueReply.objects.create(
                issue=issue,
                author=user,
                kind=AuditIssueReply.Kind.CLOSING_NOTE,
                message=message,
            )
            _save_evidence(reply, files, user)
        else:
            _save_evidence(issue, files, user)
        issue.status = AuditFinding.Status.CLOSED
        issue.closed_at = timezone.now()
        issue.closed_by = user
        issue.save(update_fields=["status", "closed_at", "closed_by", "updated_at"])
        record_audit(
            action=AuditLog.Action.UPDATE,
            module="audit",
            request=request,
            instance=issue,
            details=f"Closed audit issue {issue.reference}.",
        )
        _notify(
            issue,
            issue.responsible,
            NotificationEvent.AUDIT_ISSUE_CLOSED,
            "Audit issue closed",
            f"{issue.reference} · {issue.title}",
            "closed",
        )
        return Response(_detail(issue, user))
