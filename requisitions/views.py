from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated, AllowAny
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
from core.permissions import IsSystemAdmin

from .models import Requisition, RequisitionReview, SpecificationDelegation
from .serializers import (
    RequisitionErrorSerializer,
    RequisitionPageSerializer,
    RequisitionRejectSerializer,
    RequisitionSerializer,
    RequisitionTrackingSerializer,
    SpecificationDelegationPageSerializer,
    SpecificationDelegationSerializer,
    TechnicalSpecificationSerializer,
)
from .services import (
    approve_requisition,
    get_approvers,
    notify_delegate_assignment,
    notify_requester_specifications_returned,
    pending_specification_delegation,
    receive_requisition,
    reject_requisition,
    submit_requisition,
)

MODULE = "requisitions"


def current_user(request):
    # TEMPORARY: authentication is switched off, so fall back to the first
    # active user. Remove this and go back to request.user when auth is connected.
    if request.user.is_authenticated:
        return request.user
    return get_user_model().objects.filter(is_active=True).order_by("id").first()


class RequisitionAccessMixin:
    """Scope requisitions to their owner unless the caller is an admin.

    Drafts stay private to their owner, while anything submitted joins the
    shared pool (approval, procurement and delivery all work on it) and must
    show its emergency marking and workflow status.
    """

    permission_classes = [AllowAny]  # NOTE: Change to IsAuthenticated before wider deployment.

    def get_queryset(self):
        queryset = Requisition.objects.select_related(
            "requester", "department", "current_level", "workflow_route"
        ).prefetch_related("items__catalogue_item")
        user = current_user(self.request)
        if user is None:
            return queryset.none()
        if user.is_staff or user.is_superuser:
            return queryset
        return queryset.filter(
            Q(requester=user) | ~Q(status=Requisition.Status.DRAFT)
        )

    def get_object(self, pk):
        return get_object_or_404(self.get_queryset(), pk=pk)


def _can_decide(user, requisition):
    """Whether ``user`` may approve or reject this requisition.

    Approvers of the current level decide; administrators can always decide.
    """
    if user is None:
        return False
    if user.is_staff or user.is_superuser:
        return True
    level = requisition.current_level
    if level is None:
        return False
    return user in get_approvers(level, requisition)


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
        requester = current_user(request)
        if requester is None:
            return Response(
                {"detail": "No active user exists to act as the requester."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = RequisitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        requisition = audited_create(
            serializer, request, MODULE, notify=False, requester=requester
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


class RequisitionTrackingView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Track a requisition",
        description=(
            "The current status and approval level of a requisition, with every "
            "review decision and comment. When a requisition has been returned, "
            "needs_changes is true and latest_review holds the approver's reason."
        ),
        operation_id="requisition_tracking",
        request=None,
        responses={200: RequisitionTrackingSerializer, 404: RequisitionErrorSerializer},
    )
    def get(self, request, pk):
        requisition = self.get_object(pk)
        return Response(
            RequisitionTrackingSerializer(requisition).data, status=status.HTTP_200_OK
        )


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

        if not requisition.items.exists():
            return Response(
                {"detail": "Add at least one item before submitting."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # A draft can sit for days; an item may have been retired meanwhile.
        if requisition.items.filter(catalogue_item__is_active=False).exists():
            return Response(
                {"detail": "Remove inactive catalogue items before submitting."},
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


class RequisitionApproveView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Approve a requisition",
        description=(
            "Records an approval from the current approver (or an "
            "administrator). While approval levels remain, the requisition "
            "moves to the next one and its approvers are notified; once the "
            "last level signs off the status becomes APPROVED."
        ),
        operation_id="requisition_approve",
        request=None,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        requisition = self.get_object(pk)

        if requisition.status != Requisition.Status.SUBMITTED:
            return Response(
                {"detail": "Only submitted requisitions can be approved."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not _can_decide(current_user(request), requisition):
            return Response(
                {"detail": "You are not an approver for this requisition."},
                status=status.HTTP_403_FORBIDDEN,
            )

        before = snapshot(requisition)
        level_before = requisition.current_level
        with transaction.atomic():
            level = approve_requisition(requisition)
            RequisitionReview.objects.create(
                requisition=requisition,
                reviewer=current_user(request),
                level=level_before,
                decision=RequisitionReview.Decision.APPROVED,
            )
        requisition.refresh_from_db()

        details = (
            "Requisition approved."
            if level is None
            else f"Requisition approved. Moved to approval level '{level.name}'."
        )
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


class RequisitionRejectView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Reject a requisition",
        description=(
            "Returns a submitted requisition to draft with the approver's "
            "reason. The requisition leaves the approval pool and the "
            "requester is notified."
        ),
        operation_id="requisition_reject",
        request=RequisitionRejectSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        requisition = self.get_object(pk)

        if requisition.status != Requisition.Status.SUBMITTED:
            return Response(
                {"detail": "Only submitted requisitions can be rejected."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not _can_decide(current_user(request), requisition):
            return Response(
                {"detail": "You are not an approver for this requisition."},
                status=status.HTTP_403_FORBIDDEN,
            )

        form = RequisitionRejectSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        reason = form.validated_data["reason"].strip()

        before = snapshot(requisition)
        level_before = requisition.current_level
        with transaction.atomic():
            reject_requisition(requisition, reason)
            RequisitionReview.objects.create(
                requisition=requisition,
                reviewer=current_user(request),
                level=level_before,
                decision=RequisitionReview.Decision.REJECTED,
                comment=reason,
            )
        requisition.refresh_from_db()
        record_audit(
            action=AuditLog.Action.OTHER,
            module=MODULE,
            request=request,
            instance=requisition,
            details=f"Requisition rejected and returned to draft. Reason: {reason}",
            changes=diff(before, snapshot(requisition)),
        )

        return Response(
            RequisitionSerializer(requisition).data, status=status.HTTP_200_OK
        )


class RequisitionReceiveView(RequisitionAccessMixin, APIView):
    permission_classes = [AllowAny]  # NOTE: Change to IsSystemAdmin before wider deployment.

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Mark a requisition as received",
        description=(
            "Procurement records that the goods or services for an approved "
            "requisition have been received, which puts the requisition in "
            "line for delivery recording."
        ),
        operation_id="requisition_receive",
        request=None,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        requisition = self.get_object(pk)

        if requisition.status != Requisition.Status.APPROVED:
            return Response(
                {"detail": "Only approved requisitions can be received."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        before = snapshot(requisition)
        receive_requisition(requisition)
        requisition.refresh_from_db()
        record_audit(
            action=AuditLog.Action.OTHER,
            module=MODULE,
            request=request,
            instance=requisition,
            details="Requisition received; awaiting delivery.",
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
        delegator = current_user(request)
        if delegator is None:
            return Response(
                {"detail": "No active user exists to act as the delegator."},
                status=status.HTTP_400_BAD_REQUEST,
            )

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
            data=request.data,
            context={"request": request, "delegated_by": delegator},
        )
        serializer.is_valid(raise_exception=True)
        delegation = serializer.save(
            requisition=requisition, delegated_by=delegator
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
        user = current_user(request)
        delegations = SpecificationDelegation.objects.select_related(
            "requisition", "delegated_by", "delegated_to"
        )
        if user is None:
            delegations = delegations.none()
        else:
            delegations = delegations.filter(delegated_to=user)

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

        user = current_user(request)
        delegation = (
            requisition.specification_delegations.filter(
                status=SpecificationDelegation.Status.PENDING,
                delegated_to=user,
            ).first()
            if user is not None
            else None
        )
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