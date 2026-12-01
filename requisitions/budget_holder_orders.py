"""Read-only dispatched purchase orders within a Budget Holder's line scope."""

from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from core.permissions import IsBudgetHolder
from core.query_codes import padded_code

from .budget_holder_scope import requests_in_holder_scope
from .models import PurchaseOrder, Requisition
from .services import budget_holder_departments


class BudgetHolderPurchaseOrderPagination(PageNumberPagination):
    page_size_query_param = "page_size"
    max_page_size = 100


class BudgetHolderPurchaseOrderSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    requisition = serializers.IntegerField(source="requisition_id")
    reference = serializers.CharField()
    title = serializers.CharField(source="requisition_title")
    supplier_name = serializers.CharField()
    total = serializers.DecimalField(max_digits=18, decimal_places=2)
    currency = serializers.CharField()
    status = serializers.CharField()
    receiving_status = serializers.CharField()
    expected_delivery_date = serializers.DateField(allow_null=True)


class BudgetHolderPurchaseOrderDetailSerializer(BudgetHolderPurchaseOrderSerializer):
    lines = serializers.ListField(child=serializers.DictField())
    delivery_address = serializers.CharField()
    terms = serializers.CharField()
    dispatched_at = serializers.DateTimeField()


def holder_orders(user):
    requisitions = requests_in_holder_scope(Requisition.objects.all(), user)
    return PurchaseOrder.objects.filter(
        dispatched_at__isnull=False, requisition_id__in=requisitions.values("pk"),
    )


class BudgetHolderPurchaseOrderListView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsBudgetHolder]
    serializer_class = BudgetHolderPurchaseOrderSerializer
    pagination_class = BudgetHolderPurchaseOrderPagination

    @extend_schema(
        tags=["BUDGET HOLDER"],
        summary="List dispatched purchase orders for my budget lines",
        description=(
            "Only dispatched purchase orders for requests within the Budget Holder's cost centre scope."
        ),
        operation_id="budget_holder_purchase_orders",
        parameters=[
            OpenApiParameter("department", int, description="One of my budget departments."),
            OpenApiParameter("q", str, description="Search purchase order number, title or supplier name."),
            OpenApiParameter("receiving_status", str, enum=PurchaseOrder.ReceivingStatus.values),
            OpenApiParameter("page_size", int, description="Results per page, at most 100."),
        ],
        responses={200: BudgetHolderPurchaseOrderSerializer(many=True), 400: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        departments = budget_holder_departments(request.user)
        orders = holder_orders(request.user)
        department = request.query_params.get("department", "").strip()
        if department:
            if not department.isdigit():
                raise ValidationError({"department": "The department parameter must be a number."})
            if not departments.filter(pk=int(department)).exists():
                raise PermissionDenied("You may only view purchase orders for departments whose budget you hold.")
            orders = orders.filter(requisition__department_id=int(department))
        receiving_status = request.query_params.get("receiving_status", "").strip()
        if receiving_status:
            if receiving_status not in PurchaseOrder.ReceivingStatus.values:
                raise ValidationError({"receiving_status": "Use one of: " + ", ".join(PurchaseOrder.ReceivingStatus.values) + "."})
            orders = orders.filter(receiving_status=receiving_status)
        query = request.query_params.get("q", "").strip()
        if query:
            orders = orders.annotate(reference_code=padded_code("PO-", "pk", 6)).filter(
                Q(reference_code__icontains=query)
                | Q(requisition_title__icontains=query)
                | Q(supplier_name__icontains=query)
            )
        orders = orders.only(
            "id", "requisition_id", "requisition_title", "supplier_name", "total", "currency",
            "receiving_status", "expected_delivery_date", "disputed_at", "acknowledged_at",
            "delivery_status", "dispatched_at",
        ).order_by("-dispatched_at", "-pk")
        page = self.paginate_queryset(orders)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)


class BudgetHolderPurchaseOrderDetailView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsBudgetHolder]
    serializer_class = BudgetHolderPurchaseOrderDetailSerializer

    @extend_schema(
        tags=["BUDGET HOLDER"],
        summary="Retrieve a dispatched purchase order for my budget lines",
        operation_id="budget_holder_purchase_order_detail",
        responses={200: BudgetHolderPurchaseOrderDetailSerializer, 404: OpenApiTypes.OBJECT},
    )
    def get(self, request, pk):
        order = get_object_or_404(holder_orders(request.user), pk=pk)
        return Response(self.get_serializer(order).data)
