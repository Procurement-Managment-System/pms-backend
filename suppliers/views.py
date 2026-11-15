from django.conf import settings
from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import NotFound
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.services import audited_create, audited_update
from core.permissions import IsAdminOrReadOnly, IsSystemAdmin, CanAccessProcurement

from .models import Supplier, SupplierFollowUp
from .serializers import (
    FrontendSupplierSerializer,
    SupplierErrorSerializer,
    SupplierPageSerializer,
    SupplierSerializer,
    SupplierFollowUpSerializer,
)


class SupplierListCreateView(APIView):
    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="List suppliers",
        operation_id="supplier_list",
        request=None,
        parameters=[
            OpenApiParameter(
                "search",
                str,
                description="Search name, registration number, email, or contact person.",
            ),
            OpenApiParameter(
                "status", str, description="Filter by ACTIVE, INACTIVE, or SUSPENDED."
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter(
                "page_size", int, description="Number of results per page."
            ),
        ],
        responses={200: SupplierPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        suppliers = Supplier.objects.all()
        search = request.query_params.get("search", "").strip()
        if search:
            suppliers = suppliers.filter(
                Q(name__icontains=search)
                | Q(registration_number__icontains=search)
                | Q(email__icontains=search)
                | Q(contact_person__icontains=search)
            )

        supplier_status = request.query_params.get("status")
        if supplier_status:
            suppliers = suppliers.filter(status=supplier_status)

        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(suppliers, request, view=self)
        return paginator.get_paginated_response(
            SupplierSerializer(page, many=True).data
        )

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Create a supplier",
        operation_id="supplier_create",
        request=SupplierSerializer,
        responses={201: SupplierSerializer, 400: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        serializer = SupplierSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = request.user if request.user.is_authenticated else None
        audited_create(
            serializer,
            request,
            "suppliers",
            notify=False,
            updated_by=user,
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class SupplierDetailView(APIView):
    permission_classes = [IsSystemAdmin]

    def get_object(self, pk):
        try:
            return Supplier.objects.get(pk=pk)
        except Supplier.DoesNotExist:
            raise NotFound()

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Retrieve a supplier",
        operation_id="supplier_retrieve",
        request=None,
        responses={200: SupplierSerializer, 404: SupplierErrorSerializer},
    )
    def get(self, request, pk):
        supplier = self.get_object(pk)
        return Response(SupplierSerializer(supplier).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Partially update a supplier",
        description="Updates supplier fields. Change status to INACTIVE or SUSPENDED to deactivate a supplier; suppliers are never hard-deleted.",
        operation_id="supplier_partial_update",
        request=SupplierSerializer,
        responses={
            200: SupplierSerializer,
            400: OpenApiTypes.OBJECT,
            404: SupplierErrorSerializer,
        },
    )
    def patch(self, request, pk):
        supplier = self.get_object(pk)
        serializer = SupplierSerializer(supplier, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        user = request.user if request.user.is_authenticated else None
        audited_update(
            serializer,
            request,
            "suppliers",
            notify=False,
            updated_by=user,
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


class FrontendSupplierListView(generics.ListAPIView):
    permission_classes = [IsAdminOrReadOnly]
    serializer_class = FrontendSupplierSerializer
    queryset = Supplier.objects.order_by("name", "pk")


class FrontendSupplierDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [IsAdminOrReadOnly]
    serializer_class = FrontendSupplierSerializer
    queryset = Supplier.objects.all()
    http_method_names = ["get", "patch", "head", "options"]

    def perform_update(self, serializer):
        user = self.request.user if self.request.user.is_authenticated else None
        audited_update(
            serializer, self.request, "suppliers", notify=False, updated_by=user
        )


class SupplierPerformanceView(APIView):
    permission_classes = [CanAccessProcurement]

    def get_permissions(self):
        if settings.PMS_OPEN_ACCESS:
            return [AllowAny()]
        return super().get_permissions()

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Observed supplier performance",
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        from .services import supplier_performance

        return Response(supplier_performance(request.query_params))


class SupplierFollowUpListView(generics.ListCreateAPIView):
    permission_classes = [CanAccessProcurement]
    serializer_class = SupplierFollowUpSerializer

    def get_queryset(self):
        from rest_framework.exceptions import ValidationError

        items = SupplierFollowUp.objects.select_related(
            "supplier", "created_by", "updated_by"
        )
        supplier = self.request.query_params.get("supplier")
        if supplier:
            if not supplier.isdecimal() or len(supplier) > 18:
                raise ValidationError({"supplier": "Choose a valid supplier."})
            items = items.filter(supplier_id=int(supplier))
        return items

    def perform_create(self, serializer):
        audited_create(
            serializer,
            self.request,
            "suppliers",
            notify=False,
            created_by=self.request.user,
            updated_by=self.request.user,
        )


class SupplierFollowUpDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [CanAccessProcurement]
    serializer_class = SupplierFollowUpSerializer
    queryset = SupplierFollowUp.objects.select_related(
        "supplier", "created_by", "updated_by"
    )
    http_method_names = ["get", "patch", "head", "options"]

    def perform_update(self, serializer):
        audited_update(
            serializer,
            self.request,
            "suppliers",
            notify=False,
            updated_by=self.request.user,
        )
