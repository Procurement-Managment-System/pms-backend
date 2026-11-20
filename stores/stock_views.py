from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import F, Prefetch, Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from audit.services import audited_update
from core.permissions import CanAccessProcurement

from .models import StockIssue, StockIssueLine, StockItem, StockMovement
from .stock import adjust_stock, issue_stock
from .stock_serializers import (
    StockAdjustmentSerializer,
    StockFilterSerializer,
    StockIssueCreateSerializer,
    StockIssueFilterSerializer,
    StockIssueSerializer,
    StockItemSerializer,
    StockMovementFilterSerializer,
    StockMovementSerializer,
    StockReorderSerializer,
)
from .views import IsReceivingStoreManager


def business_date_filter(queryset, field, filters):
    kampala = ZoneInfo("Africa/Kampala")
    if start := filters.get("date_from"):
        queryset = queryset.filter(**{f"{field}__gte": datetime.combine(start, time.min, kampala)})
    if (end := filters.get("date_to")) and end < date.max:
        queryset = queryset.filter(**{f"{field}__lt": datetime.combine(end + timedelta(days=1), time.min, kampala)})
    return queryset


def _parameters(request, serializer_class):
    serializer = serializer_class(data=request.query_params)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def _issues():
    return StockIssue.objects.prefetch_related(Prefetch("lines", queryset=StockIssueLine.objects.select_related("stock_item")))


class StockItemListView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager | CanAccessProcurement]
    serializer_class = StockItemSerializer

    @extend_schema(tags=["STORES"], parameters=[StockFilterSerializer], responses=StockItemSerializer(many=True))
    def get(self, request):
        filters = _parameters(request, StockFilterSerializer)
        items = StockItem.objects.all()
        if filters.get("low_stock"):
            items = items.filter(reorder_level__isnull=False, quantity_on_hand__lte=F("reorder_level"))
        if "catalogue_item" in filters:
            items = items.filter(catalogue_item_id=filters["catalogue_item"])
        if query := filters.get("q"):
            items = items.filter(Q(item_name__icontains=query) | Q(catalogue_item__name__icontains=query)
                                 | Q(catalogue_item__code__icontains=query))
        return self.get_paginated_response(self.get_serializer(self.paginate_queryset(items), many=True).data)


class StockItemDetailView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = StockItemSerializer

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD"):
            return [(IsReceivingStoreManager | CanAccessProcurement)()]
        return super().get_permissions()

    @extend_schema(tags=["STORES"], responses=StockItemSerializer)
    def get(self, request, pk):
        return Response(self.get_serializer(get_object_or_404(StockItem, pk=pk)).data)

    @extend_schema(tags=["STORES"], request=StockReorderSerializer, responses=StockItemSerializer)
    @transaction.atomic
    def patch(self, request, pk):
        item = get_object_or_404(StockItem.objects.select_for_update(), pk=pk)
        serializer = StockReorderSerializer(item, data=request.data)
        serializer.is_valid(raise_exception=True)
        item = audited_update(serializer, request, "stores")
        return Response(self.get_serializer(item).data)


class StockMovementListView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager | CanAccessProcurement]
    serializer_class = StockMovementSerializer

    @extend_schema(tags=["STORES"], parameters=[StockMovementFilterSerializer], responses=StockMovementSerializer(many=True))
    def get(self, request, pk):
        item = get_object_or_404(StockItem, pk=pk)
        filters = _parameters(request, StockMovementFilterSerializer)
        movements = business_date_filter(item.movements.all(), "created_at", filters)
        if "movement_type" in filters:
            movements = movements.filter(movement_type=filters["movement_type"])
        return self.get_paginated_response(self.get_serializer(self.paginate_queryset(movements), many=True).data)


class StockIssueListView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = StockIssueSerializer

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD"):
            return [(IsReceivingStoreManager | CanAccessProcurement)()]
        return super().get_permissions()

    @extend_schema(tags=["STORES"], parameters=[StockIssueFilterSerializer], responses=StockIssueSerializer(many=True))
    def get(self, request):
        filters = _parameters(request, StockIssueFilterSerializer)
        issues = business_date_filter(_issues(), "issued_at", filters)
        if "department" in filters:
            issues = issues.filter(department_id=filters["department"])
        if "stock_item" in filters:
            issues = issues.filter(lines__stock_item_id=filters["stock_item"])
        return self.get_paginated_response(self.get_serializer(self.paginate_queryset(issues), many=True).data)

    @extend_schema(tags=["STORES"], request=StockIssueCreateSerializer, responses={201: StockIssueSerializer})
    def post(self, request):
        serializer = StockIssueCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        issue = issue_stock(request, serializer.validated_data)
        return Response(self.get_serializer(issue).data, status=status.HTTP_201_CREATED)


class StockIssueDetailView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager | CanAccessProcurement]
    serializer_class = StockIssueSerializer

    @extend_schema(tags=["STORES"], responses=StockIssueSerializer)
    def get(self, request, pk):
        return Response(self.get_serializer(get_object_or_404(_issues(), pk=pk)).data)


class StockAdjustmentView(GenericAPIView):
    permission_classes = [IsReceivingStoreManager]
    serializer_class = StockAdjustmentSerializer

    @extend_schema(tags=["STORES"], request=StockAdjustmentSerializer, responses={201: StockMovementSerializer})
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        movement = adjust_stock(request, serializer.validated_data)
        return Response(StockMovementSerializer(movement).data, status=status.HTTP_201_CREATED)
