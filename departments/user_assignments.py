from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from core.permissions import IsStrictSystemAdmin
from .models import Department, DepartmentMembership, PhysicalCampus, School, Section, Shop

User = get_user_model()


class AssignmentInput(serializers.Serializer):
    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.filter(is_active=True, activation_pending=False),
        error_messages={'does_not_exist': 'Select an active school.', 'incorrect_type': 'Select a school.'},
    )
    section = serializers.PrimaryKeyRelatedField(queryset=Section.objects.all(), required=False, allow_null=True)
    department = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects.filter(is_active=True, activation_pending=False),
        error_messages={'does_not_exist': 'Select an active department.', 'incorrect_type': 'Select a department.'},
    )

    def validate(self, attrs):
        school, department = attrs['school'], attrs['department']
        schools = department.campuses.all()
        matches = schools.filter(pk=school.pk).exists() if schools.exists() else department.campus == school.name
        if not matches:
            raise serializers.ValidationError({'department': 'Choose a department in the selected school.'})
        section = attrs.get('section')
        if section and section.school_id != school.pk:
            raise serializers.ValidationError({'section': 'Choose a section in the selected school.'})
        return attrs


class MembershipInput(AssignmentInput):
    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.filter(is_active=True, activation_pending=False),
        required=False, allow_null=True,
    )
    department = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects.filter(is_active=True, activation_pending=False),
        required=False, allow_null=True,
    )
    physical_campus = serializers.PrimaryKeyRelatedField(
        queryset=PhysicalCampus.objects.all(), required=False, allow_null=True,
    )
    shop = serializers.PrimaryKeyRelatedField(queryset=Shop.objects.all(), required=False, allow_null=True)
    is_primary = serializers.BooleanField(default=False)

    def validate(self, attrs):
        school = attrs.get("school")
        section = attrs.get("section")
        department = attrs.get("department")
        campus = attrs.get("physical_campus")
        shop = attrs.get("shop")
        if shop and school and shop.physical_campus_id and shop.physical_campus_id != school.physical_campus_id:
            raise serializers.ValidationError({"shop": "Choose a shop at the selected school's campus."})
        if not any((campus, school, department, section, shop)):
            raise serializers.ValidationError("Choose an organisation assignment.")
        if section and (not school or section.school_id != school.pk):
            raise serializers.ValidationError({"section": "Choose a section in the selected school."})
        if school and campus and school.physical_campus_id != campus.pk:
            raise serializers.ValidationError({"school": "Choose a school at the selected campus."})
        if attrs["is_primary"] and not (school or shop):
            raise serializers.ValidationError({"is_primary": "The default requisition assignment needs a school or shop."})
        if school and department:
            super().validate(attrs)
        if school:
            attrs["physical_campus"] = None
        return attrs


class MembershipBatchInput(serializers.Serializer):
    assignments = MembershipInput(many=True, max_length=100)

    def validate_assignments(self, assignments):
        keys = [membership_key(assignment) for assignment in assignments]
        if len(keys) != len(set(keys)):
            raise serializers.ValidationError("Each organisation assignment must be unique.")
        primary = [entry for entry in assignments if entry["is_primary"]]
        if len(primary) > 1:
            raise serializers.ValidationError("Choose one default requisition assignment.")
        if not primary:
            first_complete = next((entry for entry in assignments if entry.get("school") and entry.get("department")), None)
            if first_complete:
                first_complete["is_primary"] = True
        return assignments


MEMBERSHIP_FIELDS = ("physical_campus", "school", "department", "section", "shop")


def membership_key(values):
    return tuple(values[field].pk if values.get(field) else None for field in MEMBERSHIP_FIELDS)


def membership_data(membership):
    campus = membership.school.physical_campus if membership.school_id else membership.physical_campus
    return {
        "id": membership.pk,
        "physical_campus": campus.pk if campus else None,
        "physical_campus_name": campus.name if campus else "",
        "school": membership.school_id,
        "school_name": membership.school.name if membership.school_id else "",
        "department": membership.department_id,
        "department_name": membership.department.name if membership.department_id else "",
        "section": membership.section_id,
        "section_name": membership.section.name if membership.section_id else "",
        "is_primary": membership.is_primary,
        "assignment_source": membership.assignment_source,
        "shop": membership.shop_id,
        "shop_name": membership.shop.name if membership.shop_id else "",
    }


def save_memberships(request, user, assignments):
    all_existing = {
        tuple(getattr(membership, f"{field}_id") for field in MEMBERSHIP_FIELDS): membership
        for membership in DepartmentMembership.objects.select_for_update().filter(
            user=user, is_active=True,
        ).order_by('pk')
    }
    auth_existing = {
        key: membership for key, membership in all_existing.items()
        if membership.assignment_source == DepartmentMembership.AssignmentSource.AUTH
    }
    existing = {key: membership for key, membership in all_existing.items() if key not in auth_existing}
    desired = {membership_key(entry): entry for entry in assignments}
    saved = []
    for key, membership in auth_existing.items():
        # The PMS editor must not remove or convert a placement owned by Auth.
        desired.pop(key, None)
        saved.append(membership)
    for key, membership in existing.items():
        remains = desired.get(key)
        if membership.is_active and (remains is None or (membership.is_primary and not remains["is_primary"])):
            before = snapshot(membership)
            membership.is_primary = False
            membership.is_active = remains is not None
            membership.save(update_fields=["is_primary", "is_active"])
            record_audit(action=AuditLog.Action.UPDATE, module="departments", request=request,
                         instance=membership, details="Updated staff organisation assignments.",
                         changes=diff(before, snapshot(membership)))
    for key, entry in desired.items():
        membership = existing.get(key)
        if membership is None:
            membership = DepartmentMembership.objects.create(user=user, **entry)
            before = {}
        elif not membership.is_active or membership.is_primary != entry["is_primary"]:
            before = snapshot(membership)
            membership.is_primary = entry["is_primary"]
            membership.is_active = True
            membership.save(update_fields=["is_primary", "is_active"])
        else:
            saved.append(membership)
            continue
        record_audit(action=AuditLog.Action.UPDATE if before else AuditLog.Action.CREATE,
                     module="departments", request=request, instance=membership,
                     details="Updated staff organisation assignments.", changes=diff(before, snapshot(membership)))
        saved.append(membership)
    return saved


def requester_memberships(user):
    return DepartmentMembership.objects.filter(
        Q(is_primary=True) | Q(school__isnull=False, department__isnull=False),
        user=user, is_active=True,
    ).select_related("school", "department", "section", "shop").prefetch_related("department__campuses")


def valid_requester_membership(membership):
    school, department = membership.school, membership.department
    if (not school or not department or not school.is_active or school.activation_pending
            or not department.is_active or department.activation_pending):
        return False
    schools = list(department.campuses.all())
    return (
        (any(item.pk == school.pk for item in schools) if schools else department.campus == school.name)
        and (not membership.section_id or membership.section.school_id == school.pk)
        and (not membership.shop_id or not membership.shop.physical_campus_id
             or membership.shop.physical_campus_id == school.physical_campus_id)
    )


def assignment_data(user, membership=None, memberships=()):
    return {
        'id': user.pk, 'username': user.get_username(),
        'assignments': [membership_data(item) for item in memberships],
        'name': user.get_full_name() or user.get_username(), 'is_active': user.is_active,
        'school': membership.school_id if membership else None,
        'school_name': membership.school.name if membership and membership.school else '',
        'section': membership.section_id if membership else None,
        'section_name': membership.section.name if membership and membership.section_id else '',
        'department': membership.department_id if membership else None,
        'department_name': membership.department.name if membership and membership.department_id else '',
    }


class UserOrganisationAssignmentView(APIView):
    permission_classes = [IsStrictSystemAdmin]

    def get(self, request, pk=None):
        memberships = DepartmentMembership.objects.filter(is_active=True).select_related(
            "school__physical_campus", "physical_campus", "department", "section", "shop",
        )
        users = User.objects.order_by("username").prefetch_related(
            Prefetch("department_memberships", queryset=memberships, to_attr="active_memberships"),
        )
        if pk is not None:
            return Response(self.user_data(get_object_or_404(users, pk=pk)))
        return Response([self.user_data(user) for user in users])

    @staticmethod
    def user_data(user):
        memberships = user.active_memberships
        return assignment_data(user, next((item for item in memberships if item.is_primary), None), memberships)

    @transaction.atomic
    def patch(self, request, pk=None):
        if pk is None:
            raise MethodNotAllowed('PATCH')
        user = get_object_or_404(User.objects.select_for_update(), pk=pk)
        if "assignments" in request.data:
            form = MembershipBatchInput(data=request.data)
            form.is_valid(raise_exception=True)
            saved = save_memberships(request, user, form.validated_data["assignments"])
            return Response(assignment_data(user, next((item for item in saved if item.is_primary), None), saved))
        form = AssignmentInput(data=request.data)
        form.is_valid(raise_exception=True)
        school, department = form.validated_data['school'], form.validated_data['department']
        for previous in DepartmentMembership.objects.select_for_update().filter(
                user=user, is_primary=True).exclude(department=department).order_by('pk'):
            before = snapshot(previous)
            previous.is_primary = False
            previous.is_active = False
            previous.save(update_fields=['is_primary', 'is_active'])
            record_audit(action=AuditLog.Action.UPDATE, module='departments', request=request,
                instance=previous, details='Replaced primary school and department assignment.',
                changes=diff(before, snapshot(previous)))
        candidates = DepartmentMembership.objects.filter(user=user, department=department, shop__isnull=True)
        membership = candidates.filter(school=school, section=form.validated_data.get("section")).first()
        if membership is None:
            membership = candidates.filter(school__isnull=True, physical_campus__isnull=True).first()
        if membership is None:
            membership = candidates.filter(is_primary=True).first()
        created = membership is None
        if created:
            membership = DepartmentMembership.objects.create(user=user, department=department)
        DepartmentMembership.objects.filter(
            user=user, department=department, is_primary=True
        ).exclude(pk=membership.pk).update(is_primary=False, is_active=False)
        before = snapshot(membership)
        if 'section' in form.validated_data or membership.school_id != school.pk:
            membership.section = form.validated_data.get('section')
        membership.school = school
        membership.is_primary = True
        membership.is_active = True
        membership.save(update_fields=['school', 'section', 'is_primary', 'is_active'])
        record_audit(action=AuditLog.Action.CREATE if created else AuditLog.Action.UPDATE,
            module='departments', request=request, instance=membership,
            details=f'Assigned {user.get_username()} to {school.name} / {department.name}.',
            changes=diff({} if created else before, snapshot(membership)))
        return Response(assignment_data(user, membership))
