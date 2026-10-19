from django.db import transaction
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
from audit.services import audited_create, audited_update, diff, record_audit, snapshot

from .models import Requisition, SpecificationDelegation
from .serializers import (
    RequisitionErrorSerializer,
    RequisitionPageSerializer,
    RequisitionSerializer,
    SpecificationDelegationPageSerializer,
    SpecificationDelegationSerializer,
    TechnicalSpecificationSerializer,
)
from .services import (
    notify_delegate_assignment,
    notify_requester_specifications_returned,
    pending_specification_delegation,
    submit_requisition,
)

MODULE = "requisitions"


class RequisitionAccessMixin:
    """Scope requisitions to their owner unless the caller is an admin.

    Submitted requisitions are readable by any authenticated user (they are in
    the approval pool and must show their emergency marking), while drafts stay
    private to their owner.
    """

    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = Requisition.objects.select_related("requester", "workflow_route")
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
                description="Filter by GOODS or SERVICES.",
            ),
            OpenApiParameter(
                "is_emergency",
                bool,
                description="Filter by the emergency flag (true or false).",
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter("page_size", int, description="Number of results per page."),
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
            requisitions = requisitions.filter(request_type=request_type.upper())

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

        if pending_specification_delegation(requisition) is not None:
            return Response(
                {
                    "detail": (
                        "Technical specifications are pending. The request "
                        "cannot be submitted until the delegate returns it."
                    )
                },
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


class SpecificationDelegateView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Delegate the technical specifications of a requisition",
        description=(
            "Assigns a draft requisition to a knowledgeable user so the "
            "technical specifications can be completed. The request cannot be "
            "submitted while a delegation is pending."
        ),
        operation_id="requisition_delegate",
        request=SpecificationDelegationSerializer,
        responses={
            201: SpecificationDelegationSerializer,
            400: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        requisition = self.get_object(pk)

        if requisition.status != Requisition.Status.DRAFT:
            return Response(
                {
                    "detail": (
                        "Technical specifications can only be delegated on "
                        "draft requisitions."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if pending_specification_delegation(requisition) is not None:
            return Response(
                {
                    "detail": (
                        "This request already has a pending technical "
                        "specification delegation."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = SpecificationDelegationSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        delegation = serializer.save(
            requisition=requisition, delegated_by=request.user
        )

        record_audit(
            action=AuditLog.Action.CREATE,
            module=MODULE,
            request=request,
            instance=delegation,
            details=(
                f"Technical specifications delegated to "
                f"{delegation.delegated_to}."
            ),
        )
        notify_delegate_assignment(delegation)

        return Response(serializer.data, status=status.HTTP_201_CREATED)


class SpecificationDelegationListView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="List requisitions delegated to the logged-in user",
        description=(
            "Returns the technical specification delegations assigned to the "
            "authenticated user, most recent first."
        ),
        operation_id="specification_delegation_list",
        request=None,
        parameters=[
            OpenApiParameter(
                "status", str, description="Filter by PENDING or RETURNED."
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter(
                "page_size", int, description="Number of results per page."
            ),
        ],
        responses={200: SpecificationDelegationPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        delegations = SpecificationDelegation.objects.select_related(
            "requisition", "delegated_by", "delegated_to"
        ).filter(delegated_to=request.user)

        delegation_status = request.query_params.get("status", "").strip()
        if delegation_status:
            delegations = delegations.filter(status=delegation_status.upper())

        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(delegations, request, view=self)
        return paginator.get_paginated_response(
            SpecificationDelegationSerializer(page, many=True).data
        )


class TechnicalSpecificationView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Save the technical specifications and return the request",
        description=(
            "Saves the technical specifications on the requisition and marks "
            "the pending delegation as returned, handing control back to the "
            "requester. Only the assigned delegate may call this endpoint."
        ),
        operation_id="requisition_specifications",
        request=TechnicalSpecificationSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: RequisitionErrorSerializer,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        # Fetched without the owner scoping: the delegate is usually not the
        # requester, so access is granted through the pending delegation below.
        requisition = get_object_or_404(Requisition.objects.all(), pk=pk)

        delegation = requisition.specification_delegations.filter(
            status=SpecificationDelegation.Status.PENDING,
            delegated_to=request.user,
        ).first()
        if delegation is None:
            return Response(
                {
                    "detail": (
                        "Only the assigned delegate can save the technical "
                        "specifications."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = TechnicalSpecificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        before = snapshot(requisition)
        with transaction.atomic():
            requisition.technical_specifications = serializer.validated_data[
                "technical_specifications"
            ]
            requisition.save(
                update_fields=["technical_specifications", "updated_at"]
            )
            delegation.status = SpecificationDelegation.Status.RETURNED
            delegation.save(update_fields=["status", "updated_at"])

        record_audit(
            action=AuditLog.Action.UPDATE,
            module=MODULE,
            request=request,
            instance=requisition,
            details="Technical specifications saved by the delegate.",
            changes=diff(before, snapshot(requisition)),
        )
        record_audit(
            action=AuditLog.Action.RETURN,
            module=MODULE,
            request=request,
            instance=delegation,
            details="Request returned to the requester after the technical "
            "specifications were completed.",
        )
        notify_requester_specifications_returned(delegation)

        requisition.refresh_from_db()
        return Response(
            RequisitionSerializer(requisition).data, status=status.HTTP_200_OK
        )
