from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView


from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import IsInternalUser, IsNotStoreManager, acts_as_admin, is_auditor
from departments.models import Campus, Department
from configuration.models import FinancialYear
from requisitions.budget import finance_budget_dashboard
from .permissions import IsSystemAdmin, CanViewWorkspace, CanViewFinanceBudget
from .serializers import (
    FinanceBudgetFilterSerializer,
    FinanceBudgetDashboardSerializer,
    DepartmentDashboardQuerySerializer,
    DepartmentDashboardSerializer,
    DashboardFilterSerializer,
    DashboardSerializer,
    FrontendDashboardSerializer,
    FrontendDashboardFilterSerializer,
)
from .services import build_dashboard, build_department_dashboard, build_reviewer_dashboard, system_activity
from users.serializers import validate_role_assignment

User = get_user_model()


def _workspace_users(campus_name):
    """Return users explicitly linked to this campus by ownership or department head."""
    return User.objects.filter(
        Q(owned_campuses__name=campus_name)
        | Q(headed_department__campus=campus_name)
        | Q(owned_cost_centers__campus=campus_name)
    ).distinct()


def _workspace_activity(user_ids, days, **options):
    """Build the dashboard activity series from actions by campus-linked users."""
    return system_activity(days=days, actor_ids=user_ids, **options)


class AdminDashboardSummaryView(APIView):
    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["ADMIN DASHBOARD"],
        summary="Admin dashboard summary",
        parameters=[DashboardFilterSerializer],
        responses=DashboardSerializer,
    )
    def get(self, request):
        serializer = DashboardFilterSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        return Response(build_dashboard(filters=serializer.validated_data))


def _frontend_dashboard_payload(data, user, requested_workspace_id="", activity_options=None):
    """Adapt the established dashboard data to the frontend's camelCase contract."""
    status_names = {"active": "Active", "pending": "Pending", "inactive": "Inactive"}
    colors = {"active": "green", "pending": "yellow", "inactive": "purple"}
    config = data["system_configuration"]
    configuration_items = [
        ("approval_matrix", "Approval matrix", config["approval_matrix_enabled"]),
        ("active_delegations", "Active delegations", config["active_delegations"]),
        ("notification_rules", "Active notification rules", config["active_notification_rules"]),
        ("campuses", "Campuses", config["campuses"]),
    ]
    configuration = []
    for item_id, label, value in configuration_items:
        if value is None:
            rendered, state = "Not configured", "warning"
        elif isinstance(value, bool):
            rendered, state = ("Enabled", "success") if value else ("Disabled", "inactive")
        else:
            rendered, state = str(value), "success"
        configuration.append({"id": item_id, "label": label, "value": rendered, "status": state})

    full_name = (user.get_full_name().strip() or user.get_username()) if user.is_authenticated else "PMS workspace"
    initials = "".join(part[0].upper() for part in full_name.split()[:2])
    campuses = sorted(
        set(Campus.objects.filter(is_active=True).values_list("name", flat=True))
        | set(
            Department.objects.exclude(campus="")
            .values_list("campus", flat=True)
            .distinct()
        )
    )
    workspaces = [{"id": campus, "name": campus} for campus in campuses]
    available_workspace_ids = {workspace["id"] for workspace in workspaces}
    current_workspace_id = (
        requested_workspace_id
        if requested_workspace_id in available_workspace_ids
        else (workspaces[0]["id"] if workspaces else "")
    )

    # The user directory and user counts are system-wide. Only activity is
    # scoped to the selected campus.
    if current_workspace_id:
        workspace_users = _workspace_users(current_workspace_id)
        workspace_user_ids = list(workspace_users.values_list("id", flat=True))
        data["system_activity"] = {
            **data["system_activity"],
            **_workspace_activity(workspace_user_ids, data["system_activity"]["days"], **(activity_options or {})),
        }

    # Keep directory rows system-wide alongside the campus-filtered activity.
    users = []
    for item in data["user_activity"]["items"]:
        user_status = item["status"]
        users.append(
            {
                "id": str(item["id"]),
                "initials": item["initials"],
                "name": item["name"],
                "role": item["role"] or "Unassigned",
                "email": item["email"] or "",
                "status": status_names[user_status],
                "time": item["last_seen"].isoformat(),
                "color": colors[user_status],
            }
        )
    activity = data["system_activity"]
    recent = data["recent_admin_activity"]["items"]
    return {
        "stats": {
            "totalUsers": data["stats"]["total_users"],
            "activeUsers": data["stats"]["active_users"],
            "pendingActivation": data["stats"]["pending_activation"],
            "inactiveUsers": data["stats"]["inactive_users"],
            "configuredRoles": data["stats"]["configured_roles"] or 0,
        },
        "users": users,
        "roles": [
            {"id": str(role.pk), "name": role.name}
            for role in Group.objects.order_by("name")
        ],
        "activity": {
            "total": activity["total"],
            "changePercent": activity["change_percent"],
            "points": [
                {"date": point["date"], "label": point["date"].strftime("%b %d"), "value": point["count"]}
                for point in activity["series"]
            ],
            "records": [
                {
                    "id": str(item["id"]),
                    "date": item["created_at"].isoformat(),
                    "performedBy": item["performed_by"] or "System",
                    "action": item["action"],
                    "module": item["module"],
                    "details": item["details"] or "",
                    "status": item["status"] or "recorded",
                }
                for item in recent
            ],
        },
        "configuration": configuration,
        "notifications": [
            {
                "id": str(notification.pk),
                "message": (
                    f"{notification.title}: {notification.message}"
                    if notification.title
                    else notification.message
                ),
            }
            for notification in (user.notifications.all()[:10] if user.is_authenticated else [])
        ],
        # The current frontend uses these names as its campus options.
        "workspaces": workspaces,
        "currentWorkspaceId": current_workspace_id,
        "profile": {"name": full_name, "initials": initials},
    }


class FrontendAdminDashboardView(APIView):
    """Compatibility endpoint for the dashboard client currently in the frontend."""

    permission_classes = [CanViewWorkspace]

    @extend_schema(
        tags=["ADMIN DASHBOARD"],
        summary="Admin dashboard in frontend format",
        description=(
            "Returns the camelCase dashboard contract used by the current frontend. "
            "The optional days parameter controls the activity chart. Workspace entries "
            "combine active campus records and legacy department campus names; "
            "The user directory and user counts include all system users. Activity is limited "
            "to campus owners, department heads and cost centre owners for the selected campus."
        ),
        parameters=[
            OpenApiParameter("days", int, description="Activity chart length (1 to 366 days)."),
            OpenApiParameter("from", str, description="First included Kampala calendar date (YYYY-MM-DD). Supply with to."),
            OpenApiParameter("to", str, description="Last included Kampala calendar date (YYYY-MM-DD)."),
            OpenApiParameter("module", str, description="Audit module to include in activity totals."),
            OpenApiParameter("status", str, description="Audit status to include in activity totals."),
            OpenApiParameter("workspaceId", str, required=False, description="Selected campus name for activity metrics; the user directory remains system-wide."),
        ],
        responses=FrontendDashboardSerializer,
    )
    def get(self, request):
        query = {'days': request.query_params.get('days', 30)}
        for external, internal in [('from', 'date_from'), ('to', 'date_to'), ('module', 'module'), ('status', 'status')]:
            if external in request.query_params:
                query[internal] = request.query_params[external]
        filters = FrontendDashboardFilterSerializer(data=query)
        filters.is_valid(raise_exception=True)
        values = filters.validated_data
        days = values['days']
        activity_options = {
            'start': values.get('date_from'), 'end': values.get('date_to'),
            'module': values.get('module'), 'status': values.get('status'),
        }
        payload = _frontend_dashboard_payload(
            build_dashboard(days=days, procurement=False, activity_options=activity_options),
            request.user,
            request.query_params.get("workspaceId", ""),
            activity_options=activity_options,
        )
        serializer = FrontendDashboardSerializer(data=payload)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.data)


class RoleAssignmentSerializer(serializers.Serializer):
    """Accept the frontend's role assignment payload."""

    roleId = serializers.PrimaryKeyRelatedField(
        source="role", queryset=Group.objects.all()
    )
    workspaceId = serializers.CharField(required=False, allow_blank=True)


class RoleAssignmentResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField()


class AdminUserRoleAssignmentView(APIView):
    """Replace a user's Django Group role with the role selected by an admin."""

    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["USERS & PERMISSIONS"],
        summary="Assign a role to a user",
        description=(
            "Assigns the selected Django Group as the user's role. The workspaceId "
            "field is accepted for frontend compatibility but workspace-specific roles "
            "are not implemented in this project."
        ),
        request=RoleAssignmentSerializer,
        responses={200: RoleAssignmentResponseSerializer},
    )
    def patch(self, request, user_id):
        serializer = RoleAssignmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        target_user = get_object_or_404(get_user_model(), pk=user_id)
        role = serializer.validated_data["role"]
        validate_role_assignment(target_user, role)

        previous_roles = list(target_user.groups.values_list("name", flat=True))
        target_user.groups.set([role])
        record_audit(
            action=AuditLog.Action.UPDATE,
            module="users",
            request=request,
            instance=target_user,
            details=f"Assigned role '{role.name}' to user '{target_user.get_username()}'.",
            changes={"roles": {"from": previous_roles, "to": [role.name]}},
        )
        return Response({"success": True}, status=status.HTTP_200_OK)


class DepartmentDashboardView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager]

    @extend_schema(
        tags=["DEPARTMENT DASHBOARD"],
        summary="Department Head dashboard (DH-001)",
        description=(
            "Session authentication is required even in open-access mode. Heads default to "
            "their assigned department; staff/superusers may select any department. "
            "Admins without an assigned department must supply department. Pending means "
            "SUBMITTED at the first stage of an active standard route (or the first "
            "active global level for a request without a route), with an active department head, "
            "excluding that head's own requests. Lists are newest first and bounded by limit; "
            "counts cover all department requests. Recent Activity comes from audit records "
            "targeting this department or its requisitions, regardless of actor. "
            "Budget entry belongs to the future Budget Holder workflow. This dashboard "
            "is read-only; budget status is awaiting_budget_holder and amounts are null "
            "until that workflow supplies department budget data."
        ),
        parameters=[DepartmentDashboardQuerySerializer],
        responses={
            200: DepartmentDashboardSerializer,
            400: OpenApiResponse(description="Invalid query parameters or department selection required."),
            403: OpenApiResponse(description="Authentication required or department access denied."),
            404: OpenApiResponse(description="Department not found."),
        },
    )
    def get(self, request):
        query = DepartmentDashboardQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        department_id = query.validated_data.get("department")
        departments = Department.objects.all()
        admin = acts_as_admin(request.user)
        if not admin:
            departments = departments.filter(head=request.user)
            if not departments.exists():
                from departments.reviewers import reviewer_scopes
                assignments = list(reviewer_scopes(request.user))
                from shared_auth.grants import reviewed_shop_ids
                if assignments or reviewed_shop_ids(request.user):
                    payload = build_reviewer_dashboard(
                        request=request, assignments=assignments, department_id=department_id,
                        limit=query.validated_data["limit"],
                    )
                    return Response(DepartmentDashboardSerializer(payload).data)
                raise PermissionDenied("No department is assigned to you as head. Ask your administrator to assign one.")
            if department_id is not None and not departments.filter(pk=department_id).exists():
                raise PermissionDenied("You may only view your own department.")
        if department_id is None:
            department = departments.filter(head=request.user).first()
            if department is None:
                raise serializers.ValidationError({"department": "Select a department."})
        else:
            department = get_object_or_404(departments, pk=department_id)

        payload = build_department_dashboard(
            department=department,
            limit=query.validated_data["limit"],
            request=request,
        )
        return Response(DepartmentDashboardSerializer(payload).data)


class FinanceBudgetDashboardView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanViewFinanceBudget]

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD", "OPTIONS") and is_auditor(getattr(self.request, "user", None)):
            from core.permissions import CanAccessAudit

            return [CanAccessAudit()]
        return [permission() for permission in self.permission_classes]

    @extend_schema(
        tags=["FINANCE"],
        summary="View budgets, commitments, spending and remaining balances",
        description=(
            "Finance and administrators only, including in open-access mode. "
            "Omitted filters include all years, campuses and departments. "
            "Uses the department budget rules: remaining = allocated - committed - spent. "
            "Spent uses confirmed payments and payment dates. Unpaid approved amounts "
            "remain committed; requests charge the financial year of submission."
        ),
        parameters=[FinanceBudgetFilterSerializer],
        responses={
            200: FinanceBudgetDashboardSerializer,
            400: OpenApiResponse(description="Invalid filters"),
            403: OpenApiResponse(description="Finance access required"),
            404: OpenApiResponse(description="Filter record not found"),
        },
    )
    def get(self, request):
        query = FinanceBudgetFilterSerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        filters = {}
        for parameter, model, target in (
            ("financial_year", FinancialYear, "year"),
            ("campus", Campus, "campus"),
            ("department", Department, "department"),
        ):
            if parameter in query.validated_data:
                filters[target] = get_object_or_404(model, pk=query.validated_data[parameter])
        if "campus" in filters and "department" in filters:
            department, campus = filters["department"], filters["campus"]
            belongs = (department.campuses.filter(pk=campus.pk).exists() if department.campuses.exists()
                       else department.campus.casefold() == campus.name.casefold())
            if not belongs:
                raise serializers.ValidationError({
                    "department": "This department does not belong to the selected campus."
                })
        return Response(FinanceBudgetDashboardSerializer(finance_budget_dashboard(**filters)).data)
