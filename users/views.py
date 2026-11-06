from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from approvals.models import ApprovalLevel
from audit.services import audited_create, audited_delete, audited_update, snapshot
from core.permissions import IsSystemAdmin, IsActiveUser

from .serializers import RoleSerializer, UserSerializer, PersonalProfileSerializer

User = get_user_model()


class PersonalProfileView(GenericAPIView):
    permission_classes = [IsActiveUser]
    serializer_class = PersonalProfileSerializer

    def get(self, request):
        return Response(self.get_serializer(request.user).data)

    def patch(self, request):
        serializer = self.get_serializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class UserBase:
    queryset = User.objects.prefetch_related("groups")
    serializer_class = UserSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsSystemAdmin before wider deployment.

    def get_queryset(self):
        queryset = super().get_queryset()
        search = self.request.query_params.get("search", "").strip()
        if search:
            queryset = queryset.filter(
                Q(username__icontains=search)
                | Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(email__icontains=search)
            )

        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")

        status = self.request.query_params.get("status", "").strip().lower()
        if status:
            if status == "active":
                queryset = queryset.filter(is_active=True)
            elif status == "pending":
                queryset = queryset.filter(is_active=False, last_login__isnull=True)
            elif status == "inactive":
                queryset = queryset.filter(is_active=False, last_login__isnull=False)

        role = self.request.query_params.get("role")
        if role:
            role_value = str(role).strip()
            try:
                role_id = int(role_value)
            except (TypeError, ValueError):
                role_id = None
            if role_id is not None:
                queryset = queryset.filter(groups__id=role_id)
            else:
                queryset = queryset.filter(groups__name__iexact=role_value)
            queryset = queryset.distinct()

        return queryset


class UserListCreateView(UserBase, GenericAPIView):
    @extend_schema(
        summary="List users",
        parameters=[
            OpenApiParameter(
                "search",
                str,
                description="Search username, first name, last name, or email.",
            ),
            OpenApiParameter(
                "status",
                str,
                description="Filter by status: active, pending, or inactive.",
            ),
            OpenApiParameter(
                "is_active",
                bool,
                description="Filter by active status (true or false).",
            ),
            OpenApiParameter(
                "role",
                str,
                description="Filter by role name or group ID.",
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter("page_size", int, description="Page size."),
        ],
        responses=UserSerializer(many=True),
        tags=["USERS"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create a user",
        request=UserSerializer,
        responses={201: UserSerializer},
        tags=["USERS"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_create(serializer, request, "users", notify=False)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class UserDetailView(UserBase, GenericAPIView):
    @extend_schema(
        summary="Get a user",
        responses=UserSerializer,
        tags=["USERS"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Update a user",
        request=UserSerializer,
        responses=UserSerializer,
        tags=["USERS"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_update(serializer, request, "users", notify=False)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Deactivate a user (set is_active=False instead of deleting the row)",
        responses={204: None},
        tags=["USERS"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(instance, data={"is_active": False}, partial=True)
        serializer.is_valid(raise_exception=True)
        audited_update(serializer, request, "users", notify=False)
        return Response(status=status.HTTP_204_NO_CONTENT)


class RoleListCreateView(GenericAPIView):
    queryset = Group.objects.order_by("name")
    serializer_class = RoleSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsSystemAdmin before wider deployment.

    @extend_schema(
        summary="List roles",
        parameters=[
            OpenApiParameter("search", str, description="Search the role name."),
            OpenApiParameter("page", int, description="Page number."),
        ],
        responses=RoleSerializer(many=True),
        tags=["ROLES"],
    )
    def get(self, request):
        queryset = self.get_queryset()
        search = request.query_params.get("search", "").strip()
        if search:
            queryset = queryset.filter(name__icontains=search)
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        summary="Create a role",
        request=RoleSerializer,
        responses={201: RoleSerializer, 400: OpenApiTypes.OBJECT},
        tags=["ROLES"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        audited_create(serializer, request, "users", notify=False)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class RoleDetailView(GenericAPIView):
    queryset = Group.objects.all()
    serializer_class = RoleSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsSystemAdmin before wider deployment.

    @extend_schema(
        summary="Get a role",
        responses=RoleSerializer,
        tags=["ROLES"],
    )
    def get(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(instance).data)

    @extend_schema(
        summary="Rename a role",
        description="A role used by an approval level cannot be renamed.",
        request=RoleSerializer,
        responses={200: RoleSerializer, 400: OpenApiTypes.OBJECT},
        tags=["ROLES"],
    )
    def patch(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        if ApprovalLevel.objects.filter(role__iexact=instance.name).exists():
            return Response(
                {"detail": "This role is used by an approval level and cannot be renamed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        audited_update(serializer, request, "users", notify=False)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Delete a role",
        description=(
            "A role cannot be deleted while users hold it or an approval level uses it."
        ),
        responses={204: None, 400: OpenApiTypes.OBJECT},
        tags=["ROLES"],
    )
    def delete(self, request, pk):
        instance = get_object_or_404(self.get_queryset(), pk=pk)
        if ApprovalLevel.objects.filter(role__iexact=instance.name).exists():
            return Response(
                {"detail": "This role is used by an approval level and cannot be deleted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if instance.user_set.exists():
            return Response(
                {"detail": "This role is assigned to users. Reassign them first."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        audited_delete(instance, request, "users", notify=False)
        return Response(status=status.HTTP_204_NO_CONTENT)
