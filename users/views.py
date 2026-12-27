from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from approvals.models import ApprovalLevel
from audit.services import audited_create, audited_delete, audited_update, snapshot
from core.permissions import (
    IsActiveUser,
    IsInternalUser,
    IsNotStoreManager,
    IsStrictSystemAdmin,
)

from rest_framework import serializers
from shared_auth.auth_admin import AuthAdminError, auth_roles, listed_users, save_auth_user, users_managed_by_auth
from .serializers import RoleSerializer, UserSerializer, PersonalProfileSerializer

User = get_user_model()


class PersonalProfileView(GenericAPIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]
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
    permission_classes = [IsStrictSystemAdmin]

    def get_queryset(self):
        queryset = listed_users(super().get_queryset())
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


class AuthUserInput(serializers.Serializer):
    """A user as the System Admin enters them when accounts live in GreenHill Auth."""

    email = serializers.EmailField(required=False)
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    role_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=False)
    school = serializers.IntegerField(min_value=1, required=False, allow_null=True)

    def validate_school(self, value):
        if value is None:
            return None
        from departments.models import School
        school = School.objects.filter(pk=value, is_active=True).first()
        if school is None:
            raise serializers.ValidationError("Choose an active school.")
        return school.name


def save_through_auth(request, *, email, data):
    """Create or update the person in GreenHill Auth and PMS; ``(error_response, user, created)``."""
    name = f"{data['first_name']} {data['last_name']}".strip()
    try:
        user, created = save_auth_user(email=email, name=name, role_ids=data["role_ids"], school=data.get("school"))
    except AuthAdminError as error:
        return Response({"detail": error.message}, status=error.status), None, False
    from audit.services import record_audit
    record_audit(action="create" if created else "update", module="users", request=request, instance=user,
                 details="Saved in GreenHill Auth from PMS user management.")
    return None, user, created


class UserManagementView(GenericAPIView):
    """Where PMS accounts are managed, and the roles the System Admin can give."""

    permission_classes = [IsStrictSystemAdmin]

    @extend_schema(summary="How users are managed", responses=OpenApiTypes.OBJECT, tags=["USERS"])
    def get(self, request):
        if not users_managed_by_auth():
            roles = [{"id": group.pk, "name": group.name, "description": ""} for group in Group.objects.order_by("name")]
            return Response({"managed_by": "pms", "roles": roles})
        try:
            return Response({"managed_by": "greenhill_auth", "roles": auth_roles()})
        except AuthAdminError as error:
            return Response({"managed_by": "greenhill_auth", "roles": [], "detail": error.message},
                            status=error.status)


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
        queryset = self.get_queryset().order_by("pk")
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
        if users_managed_by_auth():
            form = AuthUserInput(data=request.data)
            form.is_valid(raise_exception=True)
            email = (form.validated_data.get("email") or "").strip().lower()
            if not email:
                return Response({"email": ["Email is required."]}, status=status.HTTP_400_BAD_REQUEST)
            if User.objects.filter(email__iexact=email).exists():
                return Response({"email": ["A user with this email already exists. Edit them instead."]},
                                status=status.HTTP_400_BAD_REQUEST)
            error, user, created = save_through_auth(request, email=email, data=form.validated_data)
            if error is not None:
                return error
            return Response(self.get_serializer(user).data,
                            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)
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
        if users_managed_by_auth():
            # The email is the person's identity in Auth, so it is not changed here.
            if not instance.email:
                return Response({"detail": "This account has no email address to find in GreenHill Auth."},
                                status=status.HTTP_400_BAD_REQUEST)
            form = AuthUserInput(data=request.data)
            form.is_valid(raise_exception=True)
            error, user, _created = save_through_auth(request, email=instance.email, data=form.validated_data)
            if error is not None:
                return error
            return Response(self.get_serializer(user).data, status=status.HTTP_200_OK)
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        audited_update(serializer, request, "users", notify=False)
        return Response(serializer.data, status=status.HTTP_200_OK)

    # Users are never deleted from PMS (nor through it from GreenHill Auth), so
    # there is no DELETE: the request answers 405 Method Not Allowed.


class RoleListCreateView(GenericAPIView):
    queryset = Group.objects.order_by("name")
    serializer_class = RoleSerializer
    permission_classes = [IsStrictSystemAdmin]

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
    permission_classes = [IsStrictSystemAdmin]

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
