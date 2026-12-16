from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from core.permissions import AuditorReadOnly, IsInternalUser, IsNotStoreManager, IsSystemAdmin, acts_as_admin

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from requisitions.models import Requisition
from requisitions.views import RequisitionAccessMixin, current_user

from .models import Delivery
from .serializers import (
    DeliveryErrorSerializer,
    DeliveryPageSerializer,
    DeliveryProblemSerializer,
    DeliveryRecordSerializer,
    DeliverySerializer,
)
from .services import record_delivery, verify_delivery

MODULE = "deliveries"


class DeliveryAccessMixin:
    """Scope deliveries to the owner of the requisition unless the caller is
    an administrator."""

    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager, AuditorReadOnly]

    def get_queryset(self):
        queryset = Delivery.objects.select_related(
            "requisition", "recorded_by", "verified_by"
        )
        user = current_user(self.request)
        if user is None:
            return queryset.none()
        if acts_as_admin(user):
            return queryset
        return queryset.filter(requisition__requester=user)


class DeliveryListAPIView(DeliveryAccessMixin, APIView):
    @extend_schema(
        tags=["DELIVERIES"],
        summary="List my delivery notifications",
        description=(
            "The deliveries of the authenticated user's own requisitions "
            "(administrators see every delivery), newest first. Each result "
            "links to the requisition the delivery belongs to."
        ),
        operation_id="delivery_list",
        request=None,
        parameters=[
            OpenApiParameter(
                "requisition", int, description="Filter by requisition ID."
            ),
            OpenApiParameter(
                "verification",
                str,
                description="Filter by pending, confirmed or disputed.",
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter(
                "page_size", int, description="Number of results per page."
            ),
        ],
        responses={200: DeliveryPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        deliveries = self.get_queryset()

        requisition = request.query_params.get("requisition")
        if requisition:
            deliveries = deliveries.filter(requisition_id=requisition)

        verification = request.query_params.get("verification")
        if verification:
            deliveries = deliveries.filter(verification=verification.strip().lower())

        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(deliveries, request, view=self)
        return paginator.get_paginated_response(
            DeliverySerializer(page, many=True).data
        )


class DeliveryDetailView(DeliveryAccessMixin, APIView):
    @extend_schema(
        tags=["DELIVERIES"],
        summary="Retrieve the delivery of a requisition",
        operation_id="delivery_retrieve",
        request=None,
        responses={200: DeliverySerializer, 404: DeliveryErrorSerializer},
    )
    def get(self, request, pk):
        delivery = get_object_or_404(self.get_queryset(), requisition_id=pk)
        return Response(
            DeliverySerializer(delivery).data, status=status.HTTP_200_OK
        )


class DeliveryRecordView(RequisitionAccessMixin, APIView):
    permission_classes = [IsSystemAdmin, AuditorReadOnly]

    @extend_schema(
        tags=["DELIVERIES"],
        summary="Record a delivery",
        description=(
            "Procurement records that a received requisition has been "
            "delivered. The requisition status becomes DELIVERED and the "
            "requester receives a delivery notification."
        ),
        operation_id="delivery_record",
        request=DeliveryRecordSerializer,
        responses={
            201: DeliverySerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: DeliveryErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, pk):
        requisition = self.get_object(pk)
        requisition = get_object_or_404(Requisition.objects.select_for_update(), pk=requisition.pk)

        if requisition.status != Requisition.Status.RECEIVED:
            return Response(
                {
                    "detail": (
                        "Only received requisitions can have a delivery "
                        "recorded."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if Delivery.objects.filter(requisition=requisition).exists():
            return Response(
                {
                    "detail": (
                        "A delivery has already been recorded for this "
                        "requisition."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        form = DeliveryRecordSerializer(data=request.data)
        form.is_valid(raise_exception=True)

        before = snapshot(requisition)
        delivery = record_delivery(
            requisition,
            recorded_by=current_user(request),
            delivered_at=form.validated_data.get("delivered_at"),
            notes=form.validated_data.get("notes", ""),
        )
        record_audit(
            action=AuditLog.Action.OTHER,
            module=MODULE,
            request=request,
            instance=delivery,
            details=f"Delivery recorded for '{requisition.title}'.",
            changes=diff(before, snapshot(requisition)),
        )

        return Response(
            DeliverySerializer(delivery).data, status=status.HTTP_201_CREATED
        )


class DeliverySettlementView(RequisitionAccessMixin, APIView):
    """Base for the requester's delivery decisions (confirm or report)."""

    def settle(self, request, pk):
        """Return ``(requisition, delivery)`` or an error ``Response``."""

        requisition = self.get_object(pk)

        if requisition.requester_id != current_user(request).pk:
            return None, Response(
                {"detail": "Only the requester can verify this delivery."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if requisition.status != Requisition.Status.DELIVERED:
            return None, Response(
                {"detail": "Only a delivered requisition can be verified."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        delivery = Delivery.objects.filter(requisition=requisition).first()
        if delivery is None:
            return None, Response(
                {"detail": "No delivery has been recorded for this requisition."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if delivery.verification != Delivery.Verification.PENDING:
            return None, Response(
                {"detail": "This delivery has already been verified."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return (requisition, delivery), None


class DeliveryConfirmView(DeliverySettlementView):
    @extend_schema(
        tags=["DELIVERIES"],
        summary="Confirm a delivery",
        description=(
            "The requester confirms that the delivery is correct. The "
            "requisition status becomes VERIFIED."
        ),
        operation_id="delivery_confirm",
        request=None,
        responses={
            200: DeliverySerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: DeliveryErrorSerializer,
        },
    )
    def post(self, request, pk):
        target, error = self.settle(request, pk)
        if error is not None:
            return error
        requisition, delivery = target

        before_delivery = snapshot(delivery)
        before_requisition = snapshot(requisition)
        verify_delivery(
            requisition,
            outcome=Delivery.Verification.CONFIRMED,
            user=current_user(request),
        )
        delivery.refresh_from_db()

        changes = diff(before_delivery, snapshot(delivery))
        changes.update(diff(before_requisition, snapshot(requisition)))
        record_audit(
            action=AuditLog.Action.OTHER,
            module=MODULE,
            request=request,
            instance=delivery,
            details=f"Delivery confirmed for '{requisition.title}'.",
            changes=changes,
        )

        return Response(
            DeliverySerializer(delivery).data, status=status.HTTP_200_OK
        )


class DeliveryReportView(DeliverySettlementView):
    @extend_schema(
        tags=["DELIVERIES"],
        summary="Report a delivery problem",
        description=(
            "The requester reports a problem with the delivery. The "
            "requisition status becomes DISPUTED and administrators are "
            "alerted."
        ),
        operation_id="delivery_report",
        request=DeliveryProblemSerializer,
        responses={
            200: DeliverySerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: DeliveryErrorSerializer,
        },
    )
    def post(self, request, pk):
        target, error = self.settle(request, pk)
        if error is not None:
            return error
        requisition, delivery = target

        form = DeliveryProblemSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        problem = form.validated_data["problem"].strip()

        before_delivery = snapshot(delivery)
        before_requisition = snapshot(requisition)
        verify_delivery(
            requisition,
            outcome=Delivery.Verification.DISPUTED,
            user=current_user(request),
            problem=problem,
        )
        delivery.refresh_from_db()

        changes = diff(before_delivery, snapshot(delivery))
        changes.update(diff(before_requisition, snapshot(requisition)))
        record_audit(
            action=AuditLog.Action.OTHER,
            module=MODULE,
            request=request,
            instance=delivery,
            details=(
                f"Problem reported for '{requisition.title}' delivery: {problem}"
            ),
            changes=changes,
        )

        return Response(
            DeliverySerializer(delivery).data, status=status.HTTP_200_OK
        )
