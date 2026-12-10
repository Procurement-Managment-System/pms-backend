from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError, RestrictedError
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.exceptions import MethodNotAllowed, NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from catalogue.models import ReviewerCategory
from configuration.models import ConfigurationChange
from core.permissions import IsStrictSystemAdmin, is_auditor
from suppliers.models import SupplierAccount
from shared_auth.grants import APPROVE_PERMISSION, REVIEW_PERMISSION, assignable_staff

from .models import CostCenter, Department, DepartmentMembership, PhysicalCampus, ReviewerAssignment, School, Section, Shop


class PhysicalCampusSerializer(serializers.ModelSerializer):
    class Meta:
        model = PhysicalCampus
        fields = ("id", "name")


class ShopSerializer(serializers.ModelSerializer):
    reviewers = serializers.PrimaryKeyRelatedField(
        queryset=get_user_model().objects.filter(is_active=True)
        .exclude(groups__name__iexact="Supplier").exclude(groups__name__iexact="Store Manager")
        .exclude(pk__in=SupplierAccount.objects.values("user_id")),
        many=True, required=False,
    )

    def validate_reviewers(self, users):
        if any(is_auditor(user) for user in users):
            raise serializers.ValidationError("Select staff who can approve requests.")
        return users

    class Meta:
        model = Shop
        fields = ("id", "name", "physical_campus", "reviewers")


class SchoolCampusSerializer(serializers.ModelSerializer):
    class Meta:
        model = School
        fields = ("id", "name", "physical_campus", "school_type")
        read_only_fields = ("name",)


class SectionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Section
        fields = ("id", "school", "parent", "name")

    def validate(self, attrs):
        section = self.instance
        school = attrs.get("school", getattr(section, "school", None))
        parent = attrs.get("parent", getattr(section, "parent", None))
        if section and school.pk != section.school_id:
            raise serializers.ValidationError({"school": "A section keeps its original school."})
        School.objects.select_for_update().get(pk=school.pk)
        name = attrs.get("name", getattr(section, "name", ""))
        if Section.objects.filter(school=school, name__iexact=name).exclude(pk=getattr(section, "pk", None)).exists():
            raise serializers.ValidationError({"name": "This school already has a section with that name."})
        seen = {section.pk} if section else set()
        while parent:
            if parent.school_id != school.pk or parent.pk in seen:
                raise serializers.ValidationError({"parent": "Choose an ancestor from the same school."})
            seen.add(parent.pk)
            parent = Section.objects.get(pk=parent.pk).parent
        return attrs


class ReviewerSerializer(serializers.ModelSerializer):
    class Meta:
        model = ReviewerAssignment
        fields = ("id", "user", "title", "school", "section", "department")

    def validate(self, attrs):
        def value(field):
            return attrs.get(field, getattr(self.instance, field, None))

        user, school, section, department = map(value, ("user", "school", "section", "department"))
        if (not user.is_active or is_auditor(user)
                or user.groups.filter(name__iexact="Supplier").exists()
                or SupplierAccount.objects.filter(user=user).exists()):
            raise serializers.ValidationError({"user": "Select an active internal user."})
        if section:
            if school and school.pk != section.school_id:
                raise serializers.ValidationError({"section": "Choose a section in the selected school."})
            school = attrs["school"] = section.school
        if school is None and department is None:
            raise serializers.ValidationError("Select a school, section or department.")
        if school and department:
            schools = department.campuses.all()
            if not (schools.filter(pk=school.pk).exists() if schools.exists() else department.campus == school.name):
                raise serializers.ValidationError({"department": "Choose a department in the selected school."})
        return attrs


class ReviewerCategorySerializer(serializers.ModelSerializer):
    department = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects.filter(is_active=True, activation_pending=False),
    )
    reviewers = serializers.PrimaryKeyRelatedField(
        queryset=get_user_model().objects.all(), many=True,
    )

    class Meta:
        model = ReviewerCategory
        fields = ("id", "name", "department", "reviewers")

    def validate(self, attrs):
        department = attrs.get("department", getattr(self.instance, "department", None))
        reviewers = attrs.get("reviewers")
        if reviewers is None and self.instance:
            reviewers = self.instance.reviewers.all()
        reviewer_ids = {reviewer.pk for reviewer in reviewers}
        members = DepartmentMembership.objects.filter(department=department, is_active=True)
        eligible = assignable_staff(REVIEW_PERMISSION).filter(
            pk__in=members.values("user_id"),
        ).filter(pk__in=reviewer_ids)
        if set(eligible.values_list("pk", flat=True)) != reviewer_ids:
            raise serializers.ValidationError({
                "reviewers": "Select active department members with a verified PMS Reviewer grant in GreenHill Auth.",
            })
        return attrs


class AuthApproverField(serializers.PrimaryKeyRelatedField):
    default_error_messages = {
        "does_not_exist": "Select staff with a verified PMS Approver grant in GreenHill Auth.",
    }

    def get_queryset(self):
        return assignable_staff(APPROVE_PERMISSION)


class SchoolApproversSerializer(serializers.ModelSerializer):
    academic_approver = AuthApproverField(allow_null=True)
    non_academic_approver = AuthApproverField(allow_null=True)

    class Meta:
        model = School
        fields = ("id", "academic_approver", "non_academic_approver")


class ShopApproversSerializer(serializers.ModelSerializer):
    services_approver = AuthApproverField(allow_null=True)

    class Meta:
        model = Shop
        fields = ("id", "services_approver")


class OrganisationApproversView(APIView):
    permission_classes = [IsStrictSystemAdmin]

    @staticmethod
    def get_serializer(kind, pk, *, lock=False, **kwargs):
        if kind == "schools":
            serializer = SchoolApproversSerializer
            records = School.objects.filter(is_active=True, activation_pending=False)
        elif kind == "shops":
            serializer = ShopApproversSerializer
            records = Shop.objects.all()
        else:
            raise NotFound()
        if lock:
            records = records.select_for_update()
        return serializer(get_object_or_404(records, pk=pk), **kwargs)

    def get(self, request, kind, pk):
        return Response(self.get_serializer(kind, pk).data)

    @transaction.atomic
    def patch(self, request, kind, pk):
        serializer = self.get_serializer(kind, pk, lock=True, data=request.data)
        return OrganisationStructureView.save_record(request, serializer, AuditLog.Action.UPDATE)


class OrganisationStructureView(APIView):
    permission_classes = [IsStrictSystemAdmin]
    serializers = {
        "physical-campuses": PhysicalCampusSerializer,
        "schools": SchoolCampusSerializer,
        "shops": ShopSerializer,
        "sections": SectionSerializer,
        "reviewers": ReviewerSerializer,
        "reviewer-categories": ReviewerCategorySerializer,
    }

    def get(self, request, kind, pk=None):
        if pk is None and kind in {"reviewer-candidates", "approver-candidates"}:
            return self.assignment_candidates(request, kind)
        serializer = get_object_or_404_serializer(kind)
        if pk is not None:
            return Response(serializer(get_object_or_404(serializer.Meta.model, pk=pk)).data)
        records = serializer.Meta.model.objects.all()
        if kind == "schools":
            records = records.filter(is_active=True, activation_pending=False)
        elif kind == "sections":
            records = records.filter(school__is_active=True, school__activation_pending=False)
        elif kind == "shops":
            records = records.prefetch_related("reviewers")
        return Response(serializer(records, many=True).data)

    @staticmethod
    def assignment_candidates(request, kind):
        if kind == "reviewer-candidates":
            department_id = serializers.IntegerField(min_value=1).run_validation(
                request.query_params.get("department"),
            )
            memberships = DepartmentMembership.objects.filter(
                is_active=True, department_id=department_id,
                department__is_active=True, department__activation_pending=False,
            ).values("user_id")
            staff = assignable_staff(REVIEW_PERMISSION).filter(pk__in=memberships)
        else:
            staff = assignable_staff(APPROVE_PERMISSION)
        return Response([
            {"id": person.pk, "name": person.get_full_name() or person.get_username()}
            for person in staff.order_by("first_name", "last_name", "pk")
        ])

    @transaction.atomic
    def post(self, request, kind, pk=None):
        serializer = get_object_or_404_serializer(kind)
        if kind == "schools" or pk is not None:
            raise MethodNotAllowed("POST")
        return self.save_record(request, serializer(data=request.data), AuditLog.Action.CREATE)

    @transaction.atomic
    def patch(self, request, kind, pk=None):
        if pk is None:
            raise MethodNotAllowed("PATCH")
        serializer = get_object_or_404_serializer(kind)
        instance = get_object_or_404(serializer.Meta.model.objects.select_for_update(), pk=pk)
        return self.save_record(request, serializer(instance, data=request.data, partial=True), AuditLog.Action.UPDATE)

    @transaction.atomic
    def delete(self, request, kind, pk=None):
        if pk is None or kind not in {"schools", "reviewers"}:
            raise MethodNotAllowed("DELETE")
        if kind == "schools":
            return self.delete_school(request, pk)
        instance = get_object_or_404(ReviewerAssignment.objects.select_for_update(), pk=pk)
        record_audit(action=AuditLog.Action.DELETE, module="departments", request=request, instance=instance)
        instance.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def delete_school(request, pk):
        school = get_object_or_404(School.objects.select_for_update(), pk=pk)
        in_use = Response(
            {"detail": "This school is in use. Remove its assignments or deactivate it to preserve its history."},
            status=status.HTTP_409_CONFLICT,
        )
        changes = ConfigurationChange.objects.filter(
            Q(status__in=[ConfigurationChange.Status.DRAFT, ConfigurationChange.Status.PENDING])
            | Q(status=ConfigurationChange.Status.APPROVED, record___activation_pending=True)
        )
        pending_assignment = any(
            str(school.pk) in {str(pk) for pk in ((record.get("details") or {}).get("campus_ids") or [])}
            for record in changes.filter(tab="Schools & departments").values_list("record", flat=True)
        )
        if (
            school.departments.exists()
            or Department.objects.filter(campus__iexact=school.name).exists()
            or CostCenter.objects.filter(campus__iexact=school.name).exists()
            or changes.filter(Q(record__id=f"campus:{school.pk}") | Q(record__scope__iexact=school.name)).exists()
            or pending_assignment
        ):
            return in_use
        try:
            with transaction.atomic():
                record_audit(
                    action=AuditLog.Action.DELETE, module="departments", request=request,
                    details=f"Deleted school {school.name}.", changes=diff(snapshot(school), {}),
                    instance=school,
                )
                school.delete()
        except (ProtectedError, RestrictedError):
            return in_use
        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def save_record(request, serializer, action):
        serializer.is_valid(raise_exception=True)
        before = snapshot(serializer.instance) if serializer.instance else {}
        if isinstance(serializer.instance, (Shop, ReviewerCategory)):
            before["reviewers"] = sorted(serializer.instance.reviewers.values_list("pk", flat=True))
        instance = serializer.save()
        after = snapshot(instance)
        if isinstance(instance, (Shop, ReviewerCategory)):
            after["reviewers"] = sorted(instance.reviewers.values_list("pk", flat=True))
        record_audit(action=action, module="departments", request=request, instance=instance,
                     changes=diff(before, after))
        code = status.HTTP_201_CREATED if action == AuditLog.Action.CREATE else status.HTTP_200_OK
        return Response(serializer.data, status=code)


def get_object_or_404_serializer(kind):
    try:
        return OrganisationStructureView.serializers[kind]
    except KeyError:
        raise NotFound()
