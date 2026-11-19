"""A holder can refer insufficient requests for independent exception review."""
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import (
    CanAccessFinance,
    IsActiveUser,
    IsInternalUser,
    IsNotStoreManager,
)
from audit.services import record_audit
from configuration.budget_documents import FINANCE, reviewers
from notifications.models import Notification
from .models import Requisition
from .serializers import RequisitionSerializer
from .services import approval_level_for_user, is_budget_holder_level


class BudgetExceptionQueueView(APIView):
    permission_classes = [CanAccessFinance]

    def get(self, request):
        from core.permissions import CanAccessFinance
        from configuration.models import WorkflowRoute
        if not CanAccessFinance().has_permission(request, self):
            raise PermissionDenied("Finance access is required.")
        items = Requisition.objects.filter(budget_exception_requested_at__isnull=False,
            status=Requisition.Status.SUBMITTED).exclude(requester=request.user).select_related("department").order_by("budget_exception_requested_at")
        record_audit(action="view", module="requisitions", request=request, details="Budget exception queue viewed.")
        return Response({"requests": [{"id": item.pk, "title": item.title,
            "department": item.department.name if item.department else "", "request_type": item.request_type,
            "reason": item.budget_exception_reason} for item in items[:100]],
            "routes": list(WorkflowRoute.objects.filter(is_active=True, is_exception_path=True).values("id", "name", "requisition_type"))})


class RequestBudgetExceptionView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

    @transaction.atomic
    def post(self, request, pk):
        item = get_object_or_404(Requisition.objects.select_for_update(), pk=pk)
        level = approval_level_for_user(request.user, item)
        if item.requester_id == request.user.pk or not is_budget_holder_level(level):
            raise PermissionDenied("Only the assigned Budget Holder can refer this request.")
        if item.status != Requisition.Status.SUBMITTED:
            raise ValidationError("Only pending requests can be referred.")
        reason = str(request.data.get("reason", "")).strip()
        if not 10 <= len(reason) <= 2000:
            raise ValidationError("Enter a reason (10–2,000 characters).")
        from .budget import request_budget
        if not request_budget(item)["requires_exception"]:
            raise ValidationError("This request is within budget.")
        if item.budget_exception_requested_at:
            return Response(RequisitionSerializer(item, context={"request": request}).data)
        finance = reviewers(FINANCE).exclude(pk__in=[request.user.pk, item.requester_id])
        if not finance.exists():
            raise ValidationError("Assign an independent Finance reviewer first.")
        item.budget_exception_requested_at = timezone.now()
        item.budget_exception_reason = reason
        item.save(update_fields=["budget_exception_requested_at", "budget_exception_reason", "updated_at"])
        Notification.objects.bulk_create([Notification(recipient=user, title="Budget exception review",
            message=f"REQ-{item.pk:04d}: {reason}", related_type="requisitions.Requisition", related_id=str(item.pk)) for user in finance])
        record_audit(action="update", module="requisitions", request=request, instance=item,
            details=f"Budget Holder referred request for exception review: {reason}")
        return Response(RequisitionSerializer(item, context={"request": request}).data)
