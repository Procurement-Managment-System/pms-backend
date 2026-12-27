"""PMS's System Administrator manages PMS's roles and permissions, which live in GreenHill Auth.

The defaults are in ``shared_auth/authorization.py`` and reach Auth through
``manage.py sync_authorization``. These endpoints read and change the copy in
Auth, as PMS's own OAuth client. People's access follows at their next session
recheck or the scheduled ``sync_greenhill_access``.

The administrator role always keeps ``ADMINISTRATOR_PERMISSIONS``, and the
roles PMS ships with cannot be deleted (the next sync would only bring them back).
"""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from audit.services import record_audit
from core.permissions import IsStrictSystemAdmin
from shared_auth import authorization
from shared_auth.auth_admin import (
    AuthAdminError,
    auth_catalogue,
    create_auth_role,
    delete_auth_role,
    set_auth_role_permissions,
    sync_catalogue,
    users_managed_by_auth,
)

NOT_MANAGED = (
    "PMS's roles and permissions are kept in GreenHill Auth. Turn on GreenHill sign-in "
    "(PMS_SSO_ENABLED) to manage them here."
)


def _failure(error):
    return Response({"detail": error.message}, status=error.status)


def _shape(data):
    """Auth's catalogue, labelled and grouped with PMS's defaults for the screen."""
    permissions = []
    for row in data.get("permissions", []):
        if not row.get("is_active", True):
            continue
        code = authorization.code_for_auth_name(row.get("name"))
        default = authorization.PERMISSIONS.get(code, {})
        permissions.append({
            "name": row.get("name"),
            "code": code or row.get("code"),
            "description": default.get("description") or row.get("description", ""),
            "group": default.get("group", "other"),
        })
    groups = [{"key": key, "name": group["name"]} for key, group in authorization.GROUPS.items()]
    if any(p["group"] == "other" for p in permissions):
        groups.append({"key": "other", "name": "Other"})
    roles = [
        {
            "id": row.get("id"),
            "name": row.get("name"),
            "code": row.get("code"),
            "description": row.get("description", ""),
            "is_active": row.get("is_active", True),
            "permissions": row.get("permissions", []),
            "user_count": row.get("user_count", 0),
            "built_in": row.get("name") in authorization.ROLES,
            "locked_permissions": sorted(authorization.locked_auth_permission_names(row.get("name"))),
        }
        for row in data.get("roles", [])
    ]
    return {"managed_by": "greenhill_auth", "groups": groups, "permissions": permissions, "roles": roles}


def _find_role(role_id):
    roles = auth_catalogue().get("roles", [])
    return next((role for role in roles if role.get("id") == role_id), None)


class RoleInput(serializers.Serializer):
    name = serializers.CharField(max_length=100)
    description = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    permissions = serializers.ListField(child=serializers.CharField(max_length=160), required=False, default=list)


class RolePermissionsInput(serializers.Serializer):
    permissions = serializers.ListField(child=serializers.CharField(max_length=160), allow_empty=True)


class SyncInput(serializers.Serializer):
    reset = serializers.BooleanField(required=False, default=False)


class RoleCatalogueView(GenericAPIView):
    """GET the roles and permissions; POST adds a role."""

    permission_classes = [IsStrictSystemAdmin]
    serializer_class = RoleInput

    @extend_schema(summary="PMS roles and permissions", responses=OpenApiTypes.OBJECT, tags=["ROLES"])
    def get(self, request):
        if not users_managed_by_auth():
            return Response({"managed_by": "pms", "detail": NOT_MANAGED})
        try:
            return Response(_shape(auth_catalogue()))
        except AuthAdminError as error:
            return _failure(error)

    @extend_schema(summary="Add a PMS role", request=RoleInput, responses=OpenApiTypes.OBJECT, tags=["ROLES"])
    def post(self, request):
        if not users_managed_by_auth():
            return Response({"detail": NOT_MANAGED}, status=status.HTTP_409_CONFLICT)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        name = values["name"].strip()
        try:
            role = create_auth_role(
                name=name, description=values["description"].strip(),
                permissions=sorted(set(values["permissions"]) | authorization.locked_auth_permission_names(name)),
                actor=request.user,
            )
        except AuthAdminError as error:
            return _failure(error)
        record_audit(action="create", module="users", request=request,
                     details=f"Added the PMS role {name} in GreenHill Auth.")
        return Response(role, status=status.HTTP_201_CREATED)


class RoleCatalogueDetailView(GenericAPIView):
    """POST replaces a role's permissions; DELETE removes a role (``?reassign_to=<role id>``)."""

    permission_classes = [IsStrictSystemAdmin]
    serializer_class = RolePermissionsInput

    @extend_schema(summary="Set a PMS role's permissions", request=RolePermissionsInput,
                   responses=OpenApiTypes.OBJECT, tags=["ROLES"])
    def post(self, request, role_id):
        if not users_managed_by_auth():
            return Response({"detail": NOT_MANAGED}, status=status.HTTP_409_CONFLICT)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            role = _find_role(role_id)
            if role is None:
                return Response({"detail": "No such PMS role."}, status=status.HTTP_404_NOT_FOUND)
            wanted = set(serializer.validated_data["permissions"])
            # The administrator role can never lose these, so PMS always keeps an administrator.
            wanted |= authorization.locked_auth_permission_names(role.get("name"))
            saved = set_auth_role_permissions(role_id, permissions=sorted(wanted), actor=request.user)
        except AuthAdminError as error:
            return _failure(error)
        record_audit(action="update", module="users", request=request,
                     details=f"Set the permissions of the PMS role {role.get('name')} in GreenHill Auth: "
                             f"{', '.join(sorted(wanted)) or 'none'}.")
        return Response(saved)

    @extend_schema(summary="Delete a PMS role", responses=OpenApiTypes.OBJECT, tags=["ROLES"])
    def delete(self, request, role_id):
        if not users_managed_by_auth():
            return Response({"detail": NOT_MANAGED}, status=status.HTTP_409_CONFLICT)
        reassign_to = request.query_params.get("reassign_to", "").strip()
        if reassign_to and not reassign_to.isdigit():
            return Response({"detail": "Choose a role to move its people to."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            role = _find_role(role_id)
            if role is None:
                return Response({"detail": "No such PMS role."}, status=status.HTTP_404_NOT_FOUND)
            if role.get("name") in authorization.ROLES:
                return Response({"detail": f"{role.get('name')} is one of PMS's own roles and cannot be deleted."},
                                status=status.HTTP_400_BAD_REQUEST)
            result = delete_auth_role(role_id, reassign_to=int(reassign_to) if reassign_to else None,
                                      actor=request.user)
        except AuthAdminError as error:
            return _failure(error)
        record_audit(action="delete", module="users", request=request,
                     details=f"Deleted the PMS role {role.get('name')} in GreenHill Auth.")
        return Response(result)


class RoleCatalogueSyncView(GenericAPIView):
    """POST ``{reset}``: bring Auth back in line with PMS's defaults, as ``sync_authorization`` does."""

    permission_classes = [IsStrictSystemAdmin]
    serializer_class = SyncInput

    @extend_schema(summary="Apply PMS's default roles and permissions", request=SyncInput,
                   responses=OpenApiTypes.OBJECT, tags=["ROLES"])
    def post(self, request):
        if not users_managed_by_auth():
            return Response({"detail": NOT_MANAGED}, status=status.HTTP_409_CONFLICT)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        reset = serializer.validated_data["reset"]
        try:
            data = sync_catalogue(reset=reset, actor=request.user)
        except AuthAdminError as error:
            return _failure(error)
        record_audit(action="update", module="users", request=request,
                     details="Reset PMS's roles to their default permissions." if reset
                     else "Added PMS's missing default roles and permissions.")
        return Response({**_shape(data), "summary": data.get("summary", {})})
