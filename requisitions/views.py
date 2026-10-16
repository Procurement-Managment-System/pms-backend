from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import (
    audited_create,
    audited_delete,
    audited_update,
    diff,
    record_audit,
    snapshot,
)

from .models import Requisition
from .serializers import (
    RequisitionErrorSerializer,
    RequisitionPageSerializer,
    RequisitionSerializer,
)
from .services import submit_requisition

MODULE = "requisitions"


class RequisitionAccessMixin:
    """Scope requisitions to their owner unless the caller is an admin.

    Submitted requisitions are readable by any authenticated user (they are in
    the approval pool and must show their emergency marking), while drafts stay
    private to their owner.
    """

    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = Requisition.objects.select_related(
            "requester", "department", "current_level", "workflow_route"
        ).prefetch_related("items__catalogue_item")
        user = self.request.user
        if user.is_staff or user.is_superuser:
            return queryset
        return queryset.filter(
            Q(requester=user) | Q(status=Requisition.Status.SUBMITTED)
        )

    def get_object(self, pk):
        return get_object_or_404(self.get_queryset(), pk=pk)


def _record_emergency_flag(request, requisition):
    record_audit(
        action=AuditLog.Action.OTHER,
        module=MODULE,
        request=request,
        instance=requisition,
        details="Requisition flagged as an emergency request.",
        changes={
            "is_emergency": {"from": False, "to": True},
            "emergency_justification": {
                "from": "",
                "to": requisition.emergency_justification,
            },
        },
    )


class RequisitionListCreateView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="List requisitions",
        operation_id="requisition_list",
        request=None,
        parameters=[
            OpenApiParameter("search", str, description="Search the title."),
            OpenApiParameter(
                "status", str, description="Filter by DRAFT or SUBMITTED."
            ),
            OpenApiParameter(
                "request_type",
                str,
                description="Filter by goods or services.",
            ),
            OpenApiParameter(
                "is_emergency",
                bool,
                description="Filter by the emergency flag (true or false).",
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter(
                "page_size", int, description="Number of results per page."
            ),
        ],
        responses={200: RequisitionPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        requisitions = self.get_queryset()

        search = request.query_params.get("search", "").strip()
        if search:
            requisitions = requisitions.filter(title__icontains=search)

        requisition_status = request.query_params.get("status", "").strip()
        if requisition_status:
            requisitions = requisitions.filter(status=requisition_status.upper())

        request_type = request.query_params.get("request_type", "").strip()
        if request_type:
            requisitions = requisitions.filter(request_type=request_type.lower())

        is_emergency = request.query_params.get("is_emergency")
        if is_emergency is not None:
            requisitions = requisitions.filter(
                is_emergency=is_emergency.strip().lower() == "true"
            )

        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(requisitions, request, view=self)
        return paginator.get_paginated_response(
            RequisitionSerializer(page, many=True).data
        )

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Create a requisition",
        description=(
            "Creates a draft requisition for the authenticated user. Flagging "
            "it as an emergency request requires a justification."
        ),
        operation_id="requisition_create",
        request=RequisitionSerializer,
        responses={201: RequisitionSerializer, 400: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        serializer = RequisitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        requisition = audited_create(
            serializer, request, MODULE, notify=False, requester=request.user
        )
        if requisition.is_emergency:
            _record_emergency_flag(request, requisition)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class RequisitionDetailView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Retrieve a requisition",
        operation_id="requisition_retrieve",
        request=None,
        responses={200: RequisitionSerializer, 404: RequisitionErrorSerializer},
    )
    def get(self, request, pk):
        requisition = self.get_object(pk)
        return Response(
            RequisitionSerializer(requisition).data, status=status.HTTP_200_OK
        )

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Partially update a requisition",
        description="Updates a draft requisition. Submitted requisitions are locked.",
        operation_id="requisition_partial_update",
        request=RequisitionSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def patch(self, request, pk):
        requisition = self.get_object(pk)
        if requisition.status != Requisition.Status.DRAFT:
            raise ValidationError(
                {"detail": "Only draft requisitions can be edited."}
            )
        serializer = RequisitionSerializer(
            requisition, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        was_emergency = requisition.is_emergency
        audited_update(serializer, request, MODULE, notify=False)
        requisition.refresh_from_db()
        if requisition.is_emergency and not was_emergency:
            _record_emergency_flag(request, requisition)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Delete a requisition",
        description="Deletes a draft requisition. Submitted requisitions are locked.",
        operation_id="requisition_delete",
        request=None,
        responses={204: None, 400: OpenApiTypes.OBJECT, 404: RequisitionErrorSerializer},
    )
    def delete(self, request, pk):
        requisition = self.get_object(pk)
        if requisition.status != Requisition.Status.DRAFT:
            return Response(
                {"detail": "Only draft requisitions can be deleted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        audited_delete(requisition, request, MODULE)
        return Response(status=status.HTTP_204_NO_CONTENT)


class RequisitionSubmitView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Submit a requisition",
        description=(
            "Submits a draft requisition. Emergency requisitions require a "
            "justification and are routed to the expedited approval path; "
            "approvers are notified immediately."
        ),
        operation_id="requisition_submit",
        request=None,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        requisition = self.get_object(pk)

        if requisition.status != Requisition.Status.DRAFT:
            return Response(
                {"detail": "Only draft requisitions can be submitted."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if requisition.is_emergency and not requisition.emergency_justification.strip():
            return Response(
                {
                    "emergency_justification": [
                        "A justification is required for an emergency request."
                    ]
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not requisition.items.exists():
            return Response(
                {"detail": "Add at least one item before submitting."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        before = snapshot(requisition)
        route = submit_requisition(requisition)
        requisition.refresh_from_db()

        details = (
            "Emergency requisition routed to the expedited approval path."
            if requisition.is_emergency
            else "Requisition submitted."
        )
        if route is not None:
            details = f"{details} Route: {route.name}."
        else:
            details = f"{details} No workflow route is configured."
        record_audit(
            action=AuditLog.Action.OTHER,
            module=MODULE,
            request=request,
            instance=requisition,
            details=details,
            changes=diff(before, snapshot(requisition)),
        )

        return Response(
            RequisitionSerializer(requisition).data, status=status.HTTP_200_OK
        )
