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
from core.permissions import IsAdminOrReadOnly

from .models import CatalogueCategory, CatalogueItem
from .serializers import (
    CatalogueCategorySerializer,
    FrontendCatalogueItemSerializer,
    CatalogueItemErrorSerializer,
    CatalogueItemPageSerializer,
    CatalogueItemSerializer,
)

TRUTHY = {"1", "true", "t", "yes", "y", "on"}
FALSY = {"0", "false", "f", "no", "n", "off"}


def _parse_bool(value, default):
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in TRUTHY:
        return True
    if normalized in FALSY:
        return False
    return default


class CatalogueItemListView(APIView):
    """List and search the approved catalogue of goods and services."""

    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

    @extend_schema(
        tags=["CATALOGUE"],
        summary="List catalogue items",
        operation_id="catalogue_item_list",
        request=None,
        parameters=[
            OpenApiParameter(
                "search",
                str,
                description="Search item name or category.",
            ),
            OpenApiParameter(
                "type",
                str,
                description="Filter by item type: goods or services.",
            ),
            OpenApiParameter(
                "category",
                str,
                description="Filter by exact category name.",
            ),
            OpenApiParameter(
                "is_active",
                str,
                description="Filter by active status (default true, only the approved list).",
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter("page_size", int, description="Number of results per page."),
        ],
        responses={200: CatalogueItemPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        items = CatalogueItem.objects.all()

        search = request.query_params.get("search", "").strip()
        if search:
            items = items.filter(
                Q(name__icontains=search) | Q(category__icontains=search)
            )

        item_type = request.query_params.get("type", "").strip()
        if item_type:
            items = items.filter(type__iexact=item_type)

        category = request.query_params.get("category", "").strip()
        if category:
            items = items.filter(category=category)

        # The catalogue is an "approved list" used to pick items, so by default
        # only active items are returned.
        is_active = _parse_bool(request.query_params.get("is_active"), default=True)
        items = items.filter(is_active=is_active)

        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(items, request, view=self)
        return paginator.get_paginated_response(
            CatalogueItemSerializer(page, many=True).data
        )

    @extend_schema(
        tags=["CATALOGUE"],
        summary="Create a catalogue item",
        operation_id="catalogue_item_create",
        request=CatalogueItemSerializer,
        responses={201: CatalogueItemSerializer, 400: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        serializer = CatalogueItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        audited_create(serializer, request, "catalogue")
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class CatalogueItemDetailView(APIView):
    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

    def get_object(self, pk):
        try:
            return CatalogueItem.objects.get(pk=pk)
        except CatalogueItem.DoesNotExist:
            raise NotFound()

    @extend_schema(
        tags=["CATALOGUE"],
        summary="Retrieve a catalogue item",
        operation_id="catalogue_item_retrieve",
        request=None,
        responses={200: CatalogueItemSerializer, 404: CatalogueItemErrorSerializer},
    )
    def get(self, request, pk):
        item = self.get_object(pk)
        return Response(CatalogueItemSerializer(item).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["CATALOGUE"],
        summary="Partially update a catalogue item",
        description=(
            "Update catalogue item fields. Set is_active to false to retire an "
            "item; items are never hard-deleted."
        ),
        operation_id="catalogue_item_partial_update",
        request=CatalogueItemSerializer,
        responses={
            200: CatalogueItemSerializer,
            400: OpenApiTypes.OBJECT,
            404: CatalogueItemErrorSerializer,
        },
    )
    def patch(self, request, pk):
        item = self.get_object(pk)
        serializer = CatalogueItemSerializer(item, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        audited_update(serializer, request, "catalogue")
        return Response(serializer.data, status=status.HTTP_200_OK)

class FrontendCatalogueListView(generics.ListCreateAPIView):
    permission_classes = [IsAdminOrReadOnly]
    serializer_class = FrontendCatalogueItemSerializer
    queryset = CatalogueItem.objects.filter(is_active=True).order_by("name", "pk")

    def perform_create(self, serializer):
        audited_create(serializer, self.request, "catalogue")


class FrontendCatalogueDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminOrReadOnly]
    serializer_class = FrontendCatalogueItemSerializer
    queryset = CatalogueItem.objects.filter(is_active=True)
    http_method_names = ["get", "patch", "delete", "head", "options"]

    def perform_update(self, serializer):
        audited_update(serializer, self.request, "catalogue")

    def perform_destroy(self, instance):
        serializer = CatalogueItemSerializer(instance, data={"is_active": False}, partial=True)
        serializer.is_valid(raise_exception=True)
        audited_update(serializer, self.request, "catalogue")


class CatalogueCategoryListView(generics.ListCreateAPIView):
    permission_classes = [IsAdminOrReadOnly]
    serializer_class = CatalogueCategorySerializer
    queryset = CatalogueCategory.objects.all()

    def perform_create(self, serializer):
        audited_create(serializer, self.request, "catalogue")


class CatalogueCategoryDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminOrReadOnly]
    serializer_class = CatalogueCategorySerializer
    queryset = CatalogueCategory.objects.all()
    http_method_names = ["get", "patch", "delete", "head", "options"]

    def perform_update(self, serializer):
        audited_update(serializer, self.request, "catalogue")

    def perform_destroy(self, instance):
        from rest_framework.exceptions import ValidationError
        if CatalogueItem.objects.filter(category=instance.name, is_active=True).exists():
            raise ValidationError({"detail": "Remove or reassign this category's catalogue items first."})
        instance.delete()
