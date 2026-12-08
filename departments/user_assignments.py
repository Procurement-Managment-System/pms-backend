from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from core.permissions import IsStrictSystemAdmin
from .models import Department, DepartmentMembership, School, Section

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


def assignment_data(user, membership=None):
    return {
        'id': user.pk, 'username': user.get_username(),
        'name': user.get_full_name() or user.get_username(), 'is_active': user.is_active,
        'school': membership.school_id if membership else None,
        'school_name': membership.school.name if membership and membership.school else '',
        'section': membership.section_id if membership else None,
        'section_name': membership.section.name if membership and membership.section_id else '',
        'department': membership.department_id if membership else None,
        'department_name': membership.department.name if membership else '',
    }


class UserOrganisationAssignmentView(APIView):
    permission_classes = [IsStrictSystemAdmin]

    def get(self, request, pk=None):
        memberships = DepartmentMembership.objects.filter(is_primary=True, is_active=True).select_related('school', 'department', 'section')
        users = User.objects.order_by('username').prefetch_related(
            Prefetch('department_memberships', queryset=memberships, to_attr='primary_memberships'))
        if pk is not None:
            user = get_object_or_404(users, pk=pk)
            return Response(assignment_data(user, next(iter(user.primary_memberships), None)))
        return Response([assignment_data(user, next(iter(user.primary_memberships), None)) for user in users])

    @transaction.atomic
    def patch(self, request, pk=None):
        if pk is None:
            raise MethodNotAllowed('PATCH')
        user = get_object_or_404(User.objects.select_for_update(), pk=pk)
        form = AssignmentInput(data=request.data)
        form.is_valid(raise_exception=True)
        school, department = form.validated_data['school'], form.validated_data['department']
        for previous in DepartmentMembership.objects.select_for_update().filter(
                user=user, is_primary=True).exclude(department=department):
            before = snapshot(previous)
            previous.is_primary = False
            previous.is_active = False
            previous.save(update_fields=['is_primary', 'is_active'])
            record_audit(action=AuditLog.Action.UPDATE, module='departments', request=request,
                instance=previous, details='Replaced primary school and department assignment.',
                changes=diff(before, snapshot(previous)))
        membership, created = DepartmentMembership.objects.get_or_create(user=user, department=department)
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
