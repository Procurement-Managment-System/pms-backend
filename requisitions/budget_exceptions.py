"""Independent review referrals for budget and approval authority exceptions."""

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiTypes, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from audit.services import record_audit
from configuration.budget_documents import FINANCE, reviewers
from configuration.models import WorkflowRoute
from core.permissions import AuditorReadOnly, CanAccessFinance, IsActiveUser, IsInternalUser, IsNotStoreManager
from notifications.models import Notification

from .budget import request_budget
from .budget_holder_scope import holder_visible_requests, limited_to_holder_scope
from .models import Requisition
from .serializers import RequisitionSerializer
from .services import approval_level_for_user, is_budget_holder, is_budget_holder_level


class BudgetExceptionQueueItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField()
    department = serializers.CharField()
    request_type = serializers.CharField()
    reason = serializers.CharField()


class BudgetExceptionRouteSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    requisition_type = serializers.CharField()


class BudgetExceptionQueueSerializer(serializers.Serializer):
    requests = BudgetExceptionQueueItemSerializer(many=True)
    routes = BudgetExceptionRouteSerializer(many=True)


class BudgetExceptionReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(min_length=10, max_length=2000)


class BudgetExceptionQueueView(GenericAPIView):
    permission_classes = [CanAccessFinance]
    serializer_class = BudgetExceptionQueueSerializer

    @extend_schema(
        tags=["FINANCE"],
        summary="List requests awaiting independent budget exception review",
        responses=BudgetExceptionQueueSerializer,
    )
    def get(self, request):
        items = Requisition.objects.filter(
            budget_exception_requested_at__isnull=False, status=Requisition.Status.SUBMITTED,
        ).exclude(requester=request.user).select_related("department").order_by("budget_exception_requested_at")
        routes = WorkflowRoute.objects.filter(is_active=True, is_exception_path=True)
        record_audit(action="view", module="requisitions", request=request, details="Budget exception queue viewed.")
        data = {
            "requests": [{
                "id": item.pk, "title": item.title,
                "department": item.department.name if item.department else "",
                "request_type": item.request_type, "reason": item.budget_exception_reason,
            } for item in items[:100]],
            "routes": routes.values("id", "name", "requisition_type"),
        }
        return Response(self.get_serializer(data).data)


class RequestBudgetExceptionView(GenericAPIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager, AuditorReadOnly]
    serializer_class = BudgetExceptionReasonSerializer

    @extend_schema(
        tags=["BUDGET HOLDER"],
        summary="Refer a request for independent budget exception review",
        request=BudgetExceptionReasonSerializer,
        responses={200: RequisitionSerializer, 400: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT, 404: OpenApiTypes.OBJECT},
    )
    @transaction.atomic
    def post(self, request, pk):
        requests = Requisition.objects.all()
        if limited_to_holder_scope(request, self):
            requests = holder_visible_requests(requests, request.user)
        item = get_object_or_404(requests.select_for_update(), pk=pk)
        level = approval_level_for_user(request.user, item)
        if item.requester_id == request.user.pk or not is_budget_holder_level(level):
            raise PermissionDenied("Only the assigned Budget Holder can refer this request.")
        form = self.get_serializer(data=request.data)
        form.is_valid(raise_exception=True)
        reason = form.validated_data["reason"]
        if item.budget_exception_requested_at:
            return Response(RequisitionSerializer(item, context={"request": request}).data)
        holder = request.user if is_budget_holder(request.user) else None
        budget = request_budget(item, holder=holder, approval_level=level)
        if not budget or not budget["requires_exception"]:
            raise ValidationError("This request is within the budget and approval rules.")
        finance = reviewers(FINANCE).exclude(pk__in=[request.user.pk, item.requester_id])
        if not finance.exists():
            raise ValidationError("Assign an independent Finance reviewer first.")
        item.budget_exception_requested_at = timezone.now()
        item.budget_exception_reason = reason
        item.save(update_fields=["budget_exception_requested_at", "budget_exception_reason", "updated_at"])
        Notification.objects.bulk_create([
            Notification(
                recipient=user, title="Budget exception review", message=f"REQ-{item.pk:04d}: {reason}",
                related_type="requisitions.Requisition", related_id=str(item.pk),
            ) for user in finance
        ])
        record_audit(
            action="update", module="requisitions", request=request, instance=item,
            details=f"Budget Holder referred request for exception review: {reason}",
        )
        return Response(RequisitionSerializer(item, context={"request": request}).data)
