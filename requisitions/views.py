from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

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
from .serializers import RequisitionSerializer
from .services import route_requisition

AUDIT_MODULE = "requisitions"


class RequisitionListCreateView(GenericAPIView):
    serializer_class = RequisitionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Requisition.objects.filter(
            requester=self.request.user
        ).prefetch_related("items__catalogue_item")

    @extend_schema(tags=["REQUISITIONS"], responses=RequisitionSerializer(many=True))
    def get(self, request):
        serializer = self.get_serializer(self.get_queryset(), many=True)
        return Response(serializer.data)

    @extend_schema(tags=["REQUISITIONS"], request=RequisitionSerializer, responses=RequisitionSerializer)
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        audited_create(serializer, request, AUDIT_MODULE, requester=request.user)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class RequisitionDetailView(GenericAPIView):
    serializer_class = RequisitionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Requisition.objects.filter(requester=self.request.user)

    @extend_schema(tags=["REQUISITIONS"], responses=RequisitionSerializer)
    def get(self, request, pk):
        requisition = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(requisition).data)

    @extend_schema(tags=["REQUISITIONS"], request=RequisitionSerializer, responses=RequisitionSerializer)
    def patch(self, request, pk):
        requisition = get_object_or_404(self.get_queryset(), pk=pk)
        if requisition.status != Requisition.Status.DRAFT:
            return Response(
                {"detail": "Only draft requisitions can be edited."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = self.get_serializer(requisition, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        audited_update(serializer, request, AUDIT_MODULE)
        return Response(serializer.data)

    @extend_schema(tags=["REQUISITIONS"], responses={204: None})
    def delete(self, request, pk):
        requisition = get_object_or_404(self.get_queryset(), pk=pk)
        if requisition.status != Requisition.Status.DRAFT:
            return Response(
                {"detail": "Only draft requisitions can be deleted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        audited_delete(requisition, request, AUDIT_MODULE)
        return Response(status=status.HTTP_204_NO_CONTENT)


class RequisitionSubmitView(GenericAPIView):
    serializer_class = RequisitionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Requisition.objects.filter(requester=self.request.user)

    @extend_schema(tags=["REQUISITIONS"], request=None, responses=RequisitionSerializer)
    def post(self, request, pk):
        requisition = get_object_or_404(self.get_queryset(), pk=pk)
        if requisition.status != Requisition.Status.DRAFT:
            return Response(
                {"detail": "This requisition has already been submitted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not requisition.items.exists():
            return Response(
                {"detail": "Add at least one item before submitting."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        before = snapshot(requisition)
        level = route_requisition(requisition)
        destination = f"approval level '{level.name}'" if level else "no approval level"
        record_audit(
            action=AuditLog.Action.UPDATE,
            module=AUDIT_MODULE,
            request=request,
            instance=requisition,
            details=f"Submitted requisition to {destination}.",
            changes=diff(before, snapshot(requisition)),
        )
        return Response(self.get_serializer(requisition).data)