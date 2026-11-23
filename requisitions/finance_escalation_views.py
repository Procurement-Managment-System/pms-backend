from django.contrib.auth import get_user_model
from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import CanAccessFinance
from notifications.models import NotificationEvent
from notifications.services import notify_users

from .finance_escalation_serializers import FinanceEscalationInputSerializer, FinanceEscalationSerializer
from .finance_escalations import CFO_ROLE_PATTERN, escalation_level, is_cfo
from .models import FinanceEscalation, Requisition
from .serializers import RequisitionErrorSerializer, RequisitionReviewDetailSerializer


class FinanceEscalationView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessFinance]
    serializer_class = FinanceEscalationInputSerializer

    @extend_schema(
        tags=["FINANCE"],
        summary="Notify the CFO about a purchase request",
        request=FinanceEscalationInputSerializer,
        responses={
            201: FinanceEscalationSerializer,
            400: RequisitionErrorSerializer,
            403: RequisitionErrorSerializer,
            404: RequisitionErrorSerializer,
            409: RequisitionErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, pk):
        if is_cfo(request.user):
            return Response(
                {"detail": "CFO users cannot escalate a purchase request to the CFO."},
                status=status.HTTP_403_FORBIDDEN,
            )
        form = self.get_serializer(data=request.data)
        form.is_valid(raise_exception=True)
        requisition = get_object_or_404(
            Requisition.objects.filter(archived_at__isnull=True).select_for_update(), pk=pk,
        )
        if requisition.status != Requisition.Status.SUBMITTED or not requisition.submitted_at:
            return Response(
                {"detail": "Only submitted purchase requests can be escalated."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if FinanceEscalation.objects.filter(
            requisition=requisition, submission_at=requisition.submitted_at,
        ).exists():
            return Response(
                {"detail": "This purchase request was already escalated to the CFO for this submission."},
                status=status.HTTP_409_CONFLICT,
            )
        level = escalation_level(request.user, requisition)
        if level is None:
            return Response(
                {"detail": "Only the assigned reviewer at the pending Finance stage can escalate this purchase request."},
                status=status.HTTP_403_FORBIDDEN,
            )
        escalation = FinanceEscalation.objects.create(
            requisition=requisition, approval_level=level, escalated_by=request.user,
            submission_at=requisition.submitted_at, reason=form.validated_data["reason"],
        )
        record_audit(
            action=AuditLog.Action.OTHER, module="approvals", request=request,
            instance=requisition, details="Finance escalated purchase request to CFO.",
            changes={"finance_escalation": {"from": None, "to": escalation.pk}},
        )
        recipients = get_user_model().objects.filter(
            is_active=True, groups__name__iregex=CFO_ROLE_PATTERN, supplier_account__isnull=True,
        ).exclude(groups__name__iexact="Supplier").exclude(
            groups__name__iexact="Store Manager",
        ).distinct()
        reference = f"REQ-{requisition.pk:04d}"
        department = requisition.department.name if requisition.department_id else "Department unavailable"
        amount = RequisitionReviewDetailSerializer(requisition).get_estimated_total(requisition)
        amount_label = f"UGX {amount:,.2f}" if amount is not None else "Amount unavailable"
        actor = request.user.get_full_name().strip() or request.user.get_username()
        notify_users(
            recipients,
            event=NotificationEvent.FINANCE_ESCALATION,
            title="Purchase request escalated to CFO",
            message=f"{reference} · {department} · {amount_label}. {actor}: {escalation.reason}",
            related=requisition, approval_level=level, submission_at=requisition.submitted_at,
        )
        return Response(FinanceEscalationSerializer(escalation).data, status=status.HTTP_201_CREATED)
