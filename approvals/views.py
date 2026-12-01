from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.generics import GenericAPIView

from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from django.db.models import Q

from audit.services import audited_create, audited_delete, audited_update
from core.permissions import AuditorReadOnly, IsAdminOrReadOnly, AuditorReadOnly

from .models import ApprovalLevel, ApprovalRule, Delegation
from .serializers import (
    ApprovalLevelSerializer,
    ApprovalRuleSerializer,
    DelegationSerializer,
)

MODULE = "approvals"


def level_has_pending_requests(level):
    from requisitions.models import Requisition
    return Requisition.objects.filter(status=Requisition.Status.SUBMITTED).filter(Q(current_level=level) | Q(workflow_route__stages__approval_level=level)).exists()

IS_ACTIVE = OpenApiParameter(
    "is_active", bool, description="Filter by active status (true or false)."
)


# ---------------------------------------------------------------- Levels
class ApprovalLevelBase:
    queryset = ApprovalLevel.objects.all()
    serializer_class = ApprovalLevelSerializer
    permission_classes = [IsAdminOrReadOnly, AuditorReadOnly]

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        return queryset


class ApprovalLevelListCreateView(ApprovalLevelBase, GenericAPIView):
    @extend_schema(
        summary="List approval levels",
        parameters=[IS_ACTIVE],
        responses=ApprovalLevelSerializer(many=True),
        tags=["APPROVAL LEVELS"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create an approval level",
        request=ApprovalLevelSerializer,
        responses={201: ApprovalLevelSerializer},
        tags=["APPROVAL LEVELS"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_create(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ApprovalLevelDetailView(ApprovalLevelBase, GenericAPIView):
    @extend_schema(
        summary="Get an approval level",
        responses=ApprovalLevelSerializer,
        tags=["APPROVAL LEVELS"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Update an approval level",
        request=ApprovalLevelSerializer,
        responses=ApprovalLevelSerializer,
        tags=["APPROVAL LEVELS"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        if level_has_pending_requests(instance) and any(field in serializer.validated_data and serializer.validated_data[field] != getattr(instance, field) for field in ('role', 'order', 'approval_limit', 'is_active')):
            raise ValidationError({'detail': 'This approval level is used by requests in progress. Create a new level for future routes.'})
        audited_update(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete an approval level",
        responses={204: None},
        tags=["APPROVAL LEVELS"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        if level_has_pending_requests(instance):
            raise ValidationError({'detail': 'This approval level is used by requests in progress and cannot be deleted.'})
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ----------------------------------------------------------------- Rules
class ApprovalRuleBase:
    queryset = ApprovalRule.objects.select_related("level")
    serializer_class = ApprovalRuleSerializer
    permission_classes = [IsAdminOrReadOnly, AuditorReadOnly]

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        method = self.request.query_params.get("procurement_method")
        if method:
            queryset = queryset.filter(procurement_method=method)
        level = self.request.query_params.get("level")
        if level:
            queryset = queryset.filter(level_id=level)
        return queryset


class ApprovalRuleListCreateView(ApprovalRuleBase, GenericAPIView):
    @extend_schema(
        summary="List approval rules",
        parameters=[
            IS_ACTIVE,
            OpenApiParameter(
                "procurement_method", str, description="Filter by procurement method."
            ),
            OpenApiParameter("level", int, description="Filter by approval level ID."),
        ],
        responses=ApprovalRuleSerializer(many=True),
        tags=["APPROVAL RULES"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create an approval rule",
        request=ApprovalRuleSerializer,
        responses={201: ApprovalRuleSerializer},
        tags=["APPROVAL RULES"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_create(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ApprovalRuleDetailView(ApprovalRuleBase, GenericAPIView):
    @extend_schema(
        summary="Get an approval rule",
        responses=ApprovalRuleSerializer,
        tags=["APPROVAL RULES"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Update an approval rule",
        request=ApprovalRuleSerializer,
        responses=ApprovalRuleSerializer,
        tags=["APPROVAL RULES"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_update(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete an approval rule",
        responses={204: None},
        tags=["APPROVAL RULES"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ----------------------------------------------------------- Delegations
class DelegationBase:
    queryset = Delegation.objects.select_related("delegator", "delegate")
    serializer_class = DelegationSerializer
    permission_classes = [IsAdminOrReadOnly, AuditorReadOnly]

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        delegator = self.request.query_params.get("delegator")
        if delegator:
            queryset = queryset.filter(delegator_id=delegator)
        delegate = self.request.query_params.get("delegate")
        if delegate:
            queryset = queryset.filter(delegate_id=delegate)
        return queryset


class DelegationListCreateView(DelegationBase, GenericAPIView):
    @extend_schema(
        summary="List delegations",
        parameters=[
            IS_ACTIVE,
            OpenApiParameter(
                "delegator", int, description="Filter by the ID of the user delegating."
            ),
            OpenApiParameter(
                "delegate",
                int,
                description="Filter by the ID of the user receiving the delegation.",
            ),
        ],
        responses=DelegationSerializer(many=True),
        tags=["DELEGATIONS"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create a delegation",
        request=DelegationSerializer,
        responses={201: DelegationSerializer},
        tags=["DELEGATIONS"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_create(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class DelegationDetailView(DelegationBase, GenericAPIView):
    @extend_schema(
        summary="Get a delegation",
        responses=DelegationSerializer,
        tags=["DELEGATIONS"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Update a delegation",
        request=DelegationSerializer,
        responses=DelegationSerializer,
        tags=["DELEGATIONS"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_update(serializer, request, MODULE, notify=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete a delegation",
        responses={204: None},
        tags=["DELEGATIONS"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        audited_delete(instance, request, MODULE, notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)
