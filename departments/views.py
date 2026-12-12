"""Explicit, documented API request logic for the departments app."""

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status
from rest_framework.pagination import PageNumberPagination

from rest_framework.response import Response
from rest_framework.views import APIView
from core.permissions import (
    IsActiveUser,
    IsRequester,
    StoreManagerRequesterLookupsOnly,
    IsInternalUser,
    IsNotStoreManager,
    IsStoreManager,
    IsSystemAdmin,
)

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot

from .models import Campus, CostCenter, Department, DepartmentMembership, Section
from .serializers import (
    CampusSerializer,
    CostCenterSerializer,
    DepartmentHeadCandidatePageSerializer,
    DepartmentHeadSerializer,
    DepartmentMembershipSerializer,
    DepartmentPageSerializer,
    DepartmentSerializer,
)

User = get_user_model()


class RequisitionLookupView(APIView):
    """Minimal active directory choices, without granting administration access."""
    # Store Managers may raise purchase requests (P3) but never read the people directory.
    permission_classes = [IsRequester, StoreManagerRequesterLookupsOnly]

    def get(self, request, kind):
        if kind == "requester":
            if request.query_params.get('workflow') == 'catalogue':
                from .catalogue_requester import requester_destinations
                return Response(requester_destinations(request.user))
            from .user_assignments import requester_memberships, valid_requester_membership

            memberships = list(requester_memberships(request.user).order_by("-is_primary", "pk"))
            if memberships:
                def choice(membership):
                    result = {
                        "campus": membership.school.name,
                        "department": str(membership.department_id),
                        "department_name": membership.department.name,
                    }
                    if membership.section_id:
                        result.update(section=membership.section_id, section_name=membership.section.name)
                    if membership.shop_id:
                        result.update(shop=membership.shop_id, shop_name=membership.shop.name)
                    return result

                choices = [choice(item) for item in memberships if valid_requester_membership(item)]
                if choices:
                    return Response({
                        **choices[0], "message": "",
                        **({"assignments": choices} if len(choices) > 1 else {}),
                    })
                return Response({"campus": "", "department": "", "department_name": "",
                    "message": "Ask your administrator to update your school and department assignment."})
            departments = Department.objects.filter(is_active=True, activation_pending=False).filter(
                Q(head=request.user) | Q(memberships__user=request.user, memberships__is_active=True, memberships__physical_campus__isnull=True)
            ).distinct()
            if not departments.exists():
                departments = Department.objects.filter(
                    is_active=True, activation_pending=False,
                    cost_centers__owner=request.user, cost_centers__is_active=True,
                    cost_centers__activation_pending=False,
                ).distinct()
            if departments.count() != 1:
                return Response({"campus": "", "department": "", "department_name": "",
                    "message": "Ask your administrator to assign your school and department."})
            department = departments.get()
            schools = department.campuses.filter(is_active=True, activation_pending=False)
            if not schools.exists() and department.campus:
                schools = Campus.objects.filter(name=department.campus, is_active=True, activation_pending=False)
            if schools.count() != 1:
                return Response({"campus": "", "department": "", "department_name": "",
                    "message": "Ask your administrator to confirm your school assignment."})
            return Response({"campus": schools.get().name, "department": str(department.pk),
                "department_name": department.name, "message": ""})
        elif kind == "schools":
            records = list(Campus.objects.filter(is_active=True, activation_pending=False).values("id", "name", "code", "is_active", "physical_campus_id"))
        elif kind == "sections":
            records = list(Section.objects.filter(school__is_active=True, school__activation_pending=False).values("id", "name", "school_id", "parent_id"))
        elif kind == "departments":
            records = [{"id": department.pk, "name": department.name, "code": department.code,
                "campus": department.campus, "is_active": department.is_active,
                "school_ids": [school.pk for school in department.campuses.all()]}
                for department in Department.objects.filter(is_active=True, activation_pending=False).prefetch_related('campuses')]
        elif kind == "cost-centers":
            records = list(CostCenter.objects.filter(is_active=True, department__is_active=True).values("id", "name", "code", "campus", "department_id", "is_active"))
        elif kind == "people":
            records = [{"id": u.pk, "full_name": u.get_full_name() or u.get_username(), "username": u.get_username(), "is_active": True} for u in User.objects.filter(is_active=True).only("id", "first_name", "last_name", "username")]
        else:
            return Response({"detail": "Lookup not found."}, status=404)
        return Response(records)


class DepartmentHeadAssignmentSerializer(serializers.Serializer):
    """Validates the request body used to assign a department head."""

    user_id = serializers.PrimaryKeyRelatedField(
        source="user",
        queryset=User.objects.filter(is_active=True),
        help_text="ID of an active user to assign as department head.",
    )


class DepartmentListCreateView(APIView):
    """List departments or create one, with each HTTP step shown explicitly."""

    permission_classes = [IsSystemAdmin]

    def get_permissions(self):
        if self.request.method == "GET":
            return [IsStoreManager()]
        if self.request.method == "POST":
            return [
                IsActiveUser(),
                IsInternalUser(),
                IsNotStoreManager(),
            ]
        return [IsSystemAdmin()]
    ordering_fields = ("name", "code", "created_at", "updated_at")

    @extend_schema(
        tags=["Departments"],
        summary="List departments",
        operation_id="departments_list",
        description="Lists departments with optional search, ordering, and page parameters.",
        parameters=[
            OpenApiParameter("search", str, description="Search campus, name, code, description, or department-head name."),
            OpenApiParameter("ordering", str, description="Order by name, code, created_at, or updated_at. Prefix with '-' for descending order."),
            OpenApiParameter("page", int, description="Page number."),
        ],
        responses=DepartmentPageSerializer,
    )
    def get(self, request):
        """GET: find, filter, order, paginate, serialize, and return departments."""

        # 1. Start with departments and fetch each head in the same database query.
        departments = Department.objects.select_related("head").all()

        # 2. If search was supplied, match it against the supported fields.
        search = request.query_params.get("search", "").strip()
        if search:
            departments = departments.filter(
                Q(name__icontains=search)
                | Q(code__icontains=search)
                | Q(campus__icontains=search)
                | Q(description__icontains=search)
                | Q(head__first_name__icontains=search)
                | Q(head__last_name__icontains=search)
            )

        # 3. Accept only documented ordering fields; default to name.
        requested_ordering = request.query_params.get("ordering", "name")
        descending = requested_ordering.startswith("-")
        ordering_field = requested_ordering[1:] if descending else requested_ordering
        if ordering_field not in self.ordering_fields:
            ordering_field = "name"
            descending = False
        if descending:
            ordering_field = f"-{ordering_field}"
        departments = departments.order_by(ordering_field)

        # 4. Paginate before serializing, then return the standard count/next/previous/results shape.
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(departments, request, view=self)
        serialized_departments = DepartmentSerializer(page, many=True)
        return paginator.get_paginated_response(serialized_departments.data)

    @extend_schema(
        tags=["Departments"],
        summary="Create a department",
        operation_id="departments_create",
        request=DepartmentSerializer,
        responses={201: DepartmentSerializer},
    )
    def post(self, request):
        """POST: validate input, save the department, audit it, and return it."""

        # 1. Pass the submitted JSON into the serializer.
        serializer = DepartmentSerializer(data=request.data)

        # 2. Validate required fields, field lengths, uniqueness, and normalization.
        #    Invalid data automatically returns HTTP 400 with field error details.
        serializer.is_valid(raise_exception=True)

        # 3. Save the validated data to the Department table.
        department = serializer.save(created_by=request.user if request.user.is_authenticated else None)

        # 4. Record who created the department and which object was created.
        record_audit(
            action=AuditLog.Action.CREATE,
            module="departments",
            request=request,
            instance=department,
            details="Created department.",
        )

        # 5. Return the saved department as JSON with HTTP 201 Created.
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class DepartmentDetailView(APIView):
    """Retrieve, update, or deactivate one department."""

    permission_classes = [IsSystemAdmin]

    def get_permissions(self):
        if self.request.method == "GET":
            return [IsStoreManager()]
        return [IsSystemAdmin()]

    def get_department(self, pk):
        """Look up one department or let Django REST Framework return HTTP 404."""

        return get_object_or_404(Department.objects.select_related("head"), pk=pk)

    @extend_schema(
        tags=["Departments"],
        summary="Get a department",
        operation_id="departments_retrieve",
        responses=DepartmentSerializer,
    )
    def get(self, request, pk):
        """GET: look up the requested department and serialize it."""

        department = self.get_department(pk)
        serializer = DepartmentSerializer(department)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Departments"],
        summary="Replace a department",
        operation_id="departments_replace",
        request=DepartmentSerializer,
        responses=DepartmentSerializer,
    )
    def put(self, request, pk):
        """PUT: require and validate a complete department representation."""

        return self.update_department(request, pk, partial=False)

    @extend_schema(
        tags=["Departments"],
        summary="Partially update a department",
        operation_id="departments_partial_update",
        request=DepartmentSerializer,
        responses=DepartmentSerializer,
    )
    def patch(self, request, pk):
        """PATCH: validate and save only the department fields supplied."""

        return self.update_department(request, pk, partial=True)

    def update_department(self, request, pk, *, partial):
        """Shared PUT/PATCH steps: load, validate, save, audit, and respond."""

        # 1. Find the existing row; a missing ID returns HTTP 404.
        department = self.get_department(pk)

        # 2. Capture its current values so the audit log can show what changed.
        before = snapshot(department)

        # 3. Validate the submitted fields. PUT requires all required fields;
        #    PATCH permits omitted fields and updates only submitted values.
        serializer = DepartmentSerializer(
            department,
            data=request.data,
            partial=partial,
        )
        serializer.is_valid(raise_exception=True)

        # 4. Persist the validated changes and take a fresh snapshot.
        department = serializer.save()
        after = snapshot(department)

        # 5. Record the update and before/after values for later review.
        record_audit(
            action=AuditLog.Action.UPDATE,
            module="departments",
            request=request,
            instance=department,
            details="Updated department.",
            changes=diff(before, after),
        )

        # 6. Return the updated record as JSON.
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Departments"],
        summary="Deactivate a department",
        operation_id="departments_deactivate",
        description="Soft-deletes the department to preserve its history and related records.",
        responses={204: None},
    )
    def delete(self, request, pk):
        """DELETE: mark the department inactive, preserve it, and record the action."""

        department = self.get_department(pk)
        before = snapshot(department)
        department.is_active = False
        department.activation_pending = False
        department.save(update_fields=["is_active", "activation_pending", "updated_at"])
        record_audit(
            action=AuditLog.Action.UPDATE,
            module="departments",
            request=request,
            instance=department,
            details="Deactivated department while preserving its history.",
            changes=diff(before, snapshot(department)),
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class AssignDepartmentHeadView(APIView):
    """Assign an active user as the head of one department."""

    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["Departments"],
        summary="Assign a department head",
        operation_id="departments_assign_head",
        request=DepartmentHeadAssignmentSerializer,
        responses=DepartmentSerializer,
    )
    def post(self, request, pk):
        """POST: validate the user ID, assign the user, audit, and return the department."""

        # 1. Find the department or return HTTP 404.
        department = get_object_or_404(Department.objects.select_related("head"), pk=pk)

        # 2. Validate that user_id exists and belongs to an active user.
        assignment = DepartmentHeadAssignmentSerializer(data=request.data)
        assignment.is_valid(raise_exception=True)
        user = assignment.validated_data["user"]

        # 3. Use the department serializer so head assignment follows the same
        #    relationship validation and response format as other department updates.
        before = snapshot(department)
        serializer = DepartmentSerializer(
            department,
            data={"head_id": user.pk},
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        department = serializer.save()

        # 4. Save an audit entry containing the changed head relationship.
        record_audit(
            action=AuditLog.Action.UPDATE,
            module="departments",
            request=request,
            instance=department,
            details="Assigned department head.",
            changes=diff(before, snapshot(department)),
        )

        return Response(serializer.data, status=status.HTTP_200_OK)


class RemoveDepartmentHeadView(APIView):
    """Clear a department's head assignment without deleting the user."""

    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["Departments"],
        summary="Remove a department head",
        operation_id="departments_remove_head",
        description="Clear the department's assigned head.",
        responses=DepartmentSerializer,
    )
    def delete(self, request, pk):
        """DELETE: clear the head, save the department, audit, and return it."""

        department = get_object_or_404(Department.objects.select_related("head"), pk=pk)
        before = snapshot(department)
        serializer = DepartmentSerializer(
            department,
            data={"head_id": None},
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        department = serializer.save()
        record_audit(
            action=AuditLog.Action.UPDATE,
            module="departments",
            request=request,
            instance=department,
            details="Removed department head.",
            changes=diff(before, snapshot(department)),
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


class AssignableUserListView(APIView):
    """List active users available in the department-head picker."""

    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["Departments"],
        summary="List department-head candidates",
        operation_id="department_head_candidates_list",
        description="Lists active users. Supports search by username, name, or email.",
        parameters=[
            OpenApiParameter("search", str, description="Search username, first name, last name, or email."),
            OpenApiParameter("page", int, description="Page number."),
        ],
        responses=DepartmentHeadCandidatePageSerializer,
    )
    def get(self, request):
        """GET: find active users, optionally search, paginate, serialize, and return them."""

        # 1. Restrict the candidate list to active accounts.
        users = User.objects.filter(
            is_active=True,
            headed_department__isnull=True,
        ).order_by(
            "last_name", "first_name", "username"
        )

        # 2. Apply the optional search term to the documented user fields.
        search = request.query_params.get("search", "").strip()
        if search:
            users = users.filter(
                Q(username__icontains=search)
                | Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(email__icontains=search)
            )

        # 3. Paginate and return the same count/next/previous/results response shape.
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(users, request, view=self)
        serialized_users = DepartmentHeadSerializer(page, many=True)
        return paginator.get_paginated_response(serialized_users.data)


class CampusListCreateView(APIView):
    """List and create persistent campus directory records."""

    permission_classes = [IsSystemAdmin]

    def get_permissions(self):
        if self.request.method == "POST":
            return [
                IsActiveUser(),
                IsInternalUser(),
                IsNotStoreManager(),
            ]
        return [IsSystemAdmin()]

    @extend_schema(tags=["Organisations"], summary="List campuses", responses=CampusSerializer(many=True))
    def get(self, request):
        campuses = Campus.objects.select_related("owner").filter(is_active=True)
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(campuses, request, view=self)
        return paginator.get_paginated_response(CampusSerializer(page, many=True).data)

    @extend_schema(tags=["Organisations"], summary="Create a campus", request=CampusSerializer, responses={201: CampusSerializer})
    def post(self, request):
        serializer = CampusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        campus = serializer.save(created_by=request.user if request.user.is_authenticated else None)
        record_audit(action=AuditLog.Action.CREATE, module="departments", request=request, instance=campus, details="Created school.")
        return Response(CampusSerializer(campus).data, status=status.HTTP_201_CREATED)


class DepartmentMembershipListCreateView(APIView):
    """List department memberships or assign a user to a department."""

    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["Departments"],
        summary="List department memberships",
        responses=DepartmentMembershipSerializer(many=True),
    )
    def get(self, request):
        memberships = DepartmentMembership.objects.select_related(
            "user", "department"
        ).all()

        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(memberships, request, view=self)

        serializer = DepartmentMembershipSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    @extend_schema(
        tags=["Departments"],
        summary="Assign a user to a department",
        request=DepartmentMembershipSerializer,
        responses={201: DepartmentMembershipSerializer},
    )
    def post(self, request):
        serializer = DepartmentMembershipSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        membership = serializer.save()

        record_audit(
            action=AuditLog.Action.CREATE,
            module="departments",
            request=request,
            instance=membership,
            details="Assigned user to department.",
        )

        return Response(
            DepartmentMembershipSerializer(membership).data,
            status=status.HTTP_201_CREATED,
        )


class DepartmentMembershipDetailView(APIView):
    """Retrieve, update, or deactivate a department membership."""

    permission_classes = [IsSystemAdmin]

    def get_membership(self, pk):
        return get_object_or_404(
            DepartmentMembership.objects.select_related(
                "user", "department"
            ),
            pk=pk,
        )

    @extend_schema(
        tags=["Departments"],
        summary="Get a department membership",
        responses=DepartmentMembershipSerializer,
    )
    def get(self, request, pk):
        membership = self.get_membership(pk)
        serializer = DepartmentMembershipSerializer(membership)
        return Response(serializer.data)

    @extend_schema(
        tags=["Departments"],
        summary="Update a department membership",
        request=DepartmentMembershipSerializer,
        responses=DepartmentMembershipSerializer,
    )
    def patch(self, request, pk):
        membership = self.get_membership(pk)
        before = snapshot(membership)

        serializer = DepartmentMembershipSerializer(
            membership,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        membership = serializer.save()

        record_audit(
            action=AuditLog.Action.UPDATE,
            module="departments",
            request=request,
            instance=membership,
            details="Updated department membership.",
            changes=diff(before, snapshot(membership)),
        )

        return Response(
            DepartmentMembershipSerializer(membership).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        tags=["Departments"],
        summary="Deactivate a department membership",
        responses={204: None},
    )
    def delete(self, request, pk):
        membership = self.get_membership(pk)
        before = snapshot(membership)

        membership.is_active = False
        membership.save(update_fields=["is_active"])

        record_audit(
            action=AuditLog.Action.UPDATE,
            module="departments",
            request=request,
            instance=membership,
            details="Deactivated department membership.",
            changes=diff(before, snapshot(membership)),
        )

        return Response(status=status.HTTP_204_NO_CONTENT)
    
    
    
class CampusDetailView(APIView):
    permission_classes = [IsSystemAdmin]

    @extend_schema(tags=["Organisations"], summary="Get a campus", responses=CampusSerializer)
    def get(self, request, pk):
        campus = get_object_or_404(Campus.objects.select_related("owner"), pk=pk)
        return Response(CampusSerializer(campus).data)

    @extend_schema(tags=["Organisations"], summary="Update a campus", request=CampusSerializer, responses=CampusSerializer)
    def patch(self, request, pk):
        campus = get_object_or_404(Campus.objects.select_related("owner"), pk=pk)
        before = snapshot(campus)
        serializer = CampusSerializer(campus, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        campus = serializer.save()
        record_audit(action=AuditLog.Action.UPDATE, module="departments", request=request, instance=campus, details="Updated campus.", changes=diff(before, snapshot(campus)))
        return Response(CampusSerializer(campus).data)

    @extend_schema(tags=["Organisations"], summary="Deactivate a campus", responses={204: None})
    def delete(self, request, pk):
        campus = get_object_or_404(Campus, pk=pk)
        before = snapshot(campus)
        campus.is_active = False
        campus.activation_pending = False
        campus.save(update_fields=["is_active", "activation_pending", "updated_at"])
        record_audit(action=AuditLog.Action.UPDATE, module="departments", request=request, instance=campus, details="Deactivated school.", changes=diff(before, snapshot(campus)))
        return Response(status=status.HTTP_204_NO_CONTENT)


class AssignedCostCenterListView(APIView):
    """Read the active cost centres owned by the signed-in account."""

    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

    @extend_schema(tags=["Organisations"], summary="List my assigned cost centres", responses=CostCenterSerializer(many=True))
    def get(self, request):
        items = CostCenter.objects.select_related("department", "owner").filter(
            owner=request.user, is_active=True, department__is_active=True,
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(items, request, view=self)
        return paginator.get_paginated_response(CostCenterSerializer(page, many=True).data)


class CostCenterListCreateView(APIView):
    permission_classes = [IsSystemAdmin]

    @extend_schema(tags=["Organisations"], summary="List cost centres", responses=CostCenterSerializer(many=True))
    def get(self, request):
        items = CostCenter.objects.select_related("department", "owner").all()
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(items, request, view=self)
        return paginator.get_paginated_response(CostCenterSerializer(page, many=True).data)

    @extend_schema(tags=["Organisations"], summary="Create a cost centre", request=CostCenterSerializer, responses={201: CostCenterSerializer})
    def post(self, request):
        serializer = CostCenterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item = serializer.save(created_by=request.user if request.user.is_authenticated else None)
        record_audit(action=AuditLog.Action.CREATE, module="departments", request=request, instance=item, details="Created cost centre.")
        return Response(CostCenterSerializer(item).data, status=status.HTTP_201_CREATED)


class CostCenterDetailView(APIView):
    permission_classes = [IsSystemAdmin]

    def get_item(self, pk):
        return get_object_or_404(CostCenter.objects.select_related("department", "owner"), pk=pk)

    @extend_schema(tags=["Organisations"], summary="Get a cost centre", responses=CostCenterSerializer)
    def get(self, request, pk):
        return Response(CostCenterSerializer(self.get_item(pk)).data)

    @extend_schema(tags=["Organisations"], summary="Update a cost centre", request=CostCenterSerializer, responses=CostCenterSerializer)
    def patch(self, request, pk):
        item = self.get_item(pk)
        before = snapshot(item)
        serializer = CostCenterSerializer(item, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        item = serializer.save()
        record_audit(action=AuditLog.Action.UPDATE, module="departments", request=request, instance=item, details="Updated cost centre.", changes=diff(before, snapshot(item)))
        return Response(CostCenterSerializer(item).data)

    @extend_schema(tags=["Organisations"], summary="Deactivate a cost centre", responses={204: None})
    def delete(self, request, pk):
        item = self.get_item(pk)
        before = snapshot(item)
        item.is_active = False
        item.activation_pending = False
        item.save(update_fields=["is_active", "activation_pending", "updated_at"])
        record_audit(action=AuditLog.Action.UPDATE, module="departments", request=request, instance=item, details="Deactivated cost centre.", changes=diff(before, snapshot(item)))
        return Response(status=status.HTTP_204_NO_CONTENT)
