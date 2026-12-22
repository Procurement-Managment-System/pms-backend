from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.exceptions import MethodNotAllowed, NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from catalogue.models import ReviewerCategory
from core.permissions import IsStrictSystemAdmin
from core.record_codes import reserve_record_code
from shared_auth.grants import REVIEW_PERMISSION, assignable_staff, organisation_approvers, shop_reviewers

from .reviewers import department_reviewers
from .models import Department, PhysicalCampus, ReviewerAssignment, School, Section, Shop


def staff_name(user):
    return (user.get_full_name() or user.get_username()) if user else None


def people_list(staff):
    return [
        {"id": person.pk, "name": staff_name(person), "email": person.email}
        for person in staff.order_by("first_name", "last_name", "pk")
    ]


def approver_list(**scope):
    """The people who approve for a school or shop, as GreenHill Auth decides it."""
    from shared_auth.grants import requisition_approvers
    return people_list(requisition_approvers(**scope))


class PhysicalCampusSerializer(serializers.ModelSerializer):
    class Meta:
        model = PhysicalCampus
        fields = ("id", "name")


class ShopSerializer(serializers.ModelSerializer):
    # Both come from GreenHill Auth (role + shop grant); PMS only shows them.
    approvers = serializers.SerializerMethodField()
    reviewers = serializers.SerializerMethodField()

    def get_reviewers(self, shop):
        return people_list(shop_reviewers(shop))

    class Meta:
        model = Shop
        fields = ("id", "name", "physical_campus", "reviewers", "approvers")

    def get_approvers(self, shop):
        return approver_list(shop=shop)


class SchoolCampusSerializer(serializers.ModelSerializer):
    approvers = serializers.SerializerMethodField()

    class Meta:
        model = School
        fields = ("id", "name", "physical_campus", "school_type", "approvers")
        read_only_fields = ("name",)

    def get_approvers(self, school):
        return approver_list(school=school)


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
    """Read-only: reviewer scopes are synced from GreenHill Auth placements."""

    class Meta:
        model = ReviewerAssignment
        fields = (
            "id", "user", "title", "school", "section", "department",
            "assignment_source", "is_active",
        )
        read_only_fields = fields


class ReviewerCategorySerializer(serializers.ModelSerializer):
    reviewers = serializers.SerializerMethodField()
    reviewer_names = serializers.SerializerMethodField()
    department = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects.filter(is_active=True, activation_pending=False),
    )

    class Meta:
        model = ReviewerCategory
        fields = ("id", "name", "department", "reviewers", "reviewer_names")

    def get_reviewer_names(self, category):
        return {person.pk: staff_name(person) for person in self.eligible_reviewers(category)}

    def get_reviewers(self, category):
        return list(self.eligible_reviewers(category).values_list("pk", flat=True))

    @staticmethod
    def eligible_reviewers(category):
        return department_reviewers(pk=category.department_id).order_by("first_name", "last_name", "pk")

    def validate(self, attrs):
        department = attrs.get("department", getattr(self.instance, "department", None))
        department = Department.objects.select_for_update().filter(
            pk=department.pk, is_active=True, activation_pending=False,
        ).first()
        if department is None:
            raise serializers.ValidationError({"department": "Choose an active shared department."})
        return attrs


class AuthReviewerField(serializers.PrimaryKeyRelatedField):
    default_error_messages = {
        "does_not_exist": "Select staff with a verified PMS Reviewer grant in GreenHill Auth.",
    }

    def get_queryset(self):
        return assignable_staff(REVIEW_PERMISSION)


class SharedDepartmentSerializer(serializers.ModelSerializer):
    head = AuthReviewerField(source="reviewer_head", allow_null=True, required=False)
    reviewer_staff = AuthReviewerField(many=True, required=False)
    head_name = serializers.SerializerMethodField()
    reviewer_names = serializers.SerializerMethodField()
    # Everyone who can review for the department now: its members (Auth
    # placements or PMS memberships) and reviewer staff with a current Reviewer grant.
    eligible_reviewer_names = serializers.SerializerMethodField()

    class Meta:
        model = Department
        fields = (
            "id", "name", "code", "head", "head_name", "reviewer_staff", "reviewer_names",
            "eligible_reviewer_names",
        )
        read_only_fields = ("id", "code")

    def get_head_name(self, department):
        return staff_name(department.reviewer_head)

    def get_reviewer_names(self, department):
        return {person.pk: staff_name(person) for person in department.reviewer_staff.all()}

    def get_eligible_reviewer_names(self, department):
        reviewers = department_reviewers(pk=department.pk).order_by("first_name", "last_name", "pk")
        return {person.pk: staff_name(person) for person in reviewers}

    def create(self, validated_data):
        return super().create({**validated_data, "code": reserve_record_code("department")})


class OrganisationApproversView(APIView):
    """Read-only: who approves for a school or shop.

    Approvers are not assigned in PMS. Anyone with the Approver role in
    GreenHill Auth who is linked to the school (placement) or shop (shop
    grant) approves its requests.
    """
    permission_classes = [IsStrictSystemAdmin]

    def get(self, request, kind, pk):
        if kind == "schools":
            school = get_object_or_404(School.objects.filter(is_active=True, activation_pending=False), pk=pk)
            return Response(approver_list(school=school))
        if kind == "shops":
            return Response(approver_list(shop=get_object_or_404(Shop, pk=pk)))
        raise NotFound()


class OrganisationStructureView(APIView):
    permission_classes = [IsStrictSystemAdmin]
    serializers = {
        "physical-campuses": PhysicalCampusSerializer,
        "schools": SchoolCampusSerializer,
        "shops": ShopSerializer,
        "sections": SectionSerializer,
        "reviewers": ReviewerSerializer,
        "reviewer-categories": ReviewerCategorySerializer,
        "shared-departments": SharedDepartmentSerializer,
    }

    def get(self, request, kind, pk=None):
        if pk is None and kind in {"reviewer-candidates", "department-reviewer-candidates"}:
            return self.assignment_candidates(request, kind)
        serializer = get_object_or_404_serializer(kind)
        if pk is not None:
            return Response(serializer(get_object_or_404(serializer.Meta.model, pk=pk)).data)
        records = serializer.Meta.model.objects.all()
        if kind == "schools":
            records = records.filter(is_active=True, activation_pending=False)
        elif kind == "sections":
            records = records.filter(school__is_active=True, school__activation_pending=False)
        elif kind == "shared-departments":
            records = records.filter(is_active=True, activation_pending=False).select_related("reviewer_head").prefetch_related("reviewer_staff")
        elif kind == "reviewers":
            records = records.filter(is_active=True)
        elif kind == "reviewer-categories":
            records = records.select_related("department").prefetch_related("department__reviewer_staff")
        return Response(serializer(records, many=True).data)

    @staticmethod
    def assignment_candidates(request, kind):
        if kind == "reviewer-candidates":
            department_id = serializers.IntegerField(min_value=1).run_validation(
                request.query_params.get("department"),
            )
            staff = department_reviewers(pk=department_id)
        else:
            staff = assignable_staff(REVIEW_PERMISSION)
        return Response([
            {"id": person.pk, "name": person.get_full_name() or person.get_username()}
            for person in staff.order_by("first_name", "last_name", "pk")
        ])

    @transaction.atomic
    def post(self, request, kind, pk=None):
        serializer = get_object_or_404_serializer(kind)
        # Schools and reviewer scopes come from GreenHill Auth.
        if kind in {"schools", "reviewers"} or pk is not None:
            raise MethodNotAllowed("POST")
        return self.save_record(request, serializer(data=request.data), AuditLog.Action.CREATE)

    @transaction.atomic
    def patch(self, request, kind, pk=None):
        if pk is None or kind in {"schools", "reviewers"}:
            # Schools and reviewer scopes come from GreenHill Auth; change them there.
            raise MethodNotAllowed("PATCH")
        serializer = get_object_or_404_serializer(kind)
        records = serializer.Meta.model.objects.select_for_update()
        if kind == "shared-departments":
            records = records.filter(is_active=True, activation_pending=False)
        instance = get_object_or_404(records, pk=pk)
        return self.save_record(request, serializer(instance, data=request.data, partial=True), AuditLog.Action.UPDATE)

    def delete(self, request, kind, pk=None):
        # Schools and reviewer scopes come from GreenHill Auth and are not removed here.
        raise MethodNotAllowed("DELETE")

    @staticmethod
    def save_record(request, serializer, action):
        serializer.is_valid(raise_exception=True)
        before = snapshot(serializer.instance) if serializer.instance else {}
        if isinstance(serializer.instance, ReviewerCategory):
            before["reviewers"] = ReviewerCategorySerializer(serializer.instance).data["reviewers"]
        if isinstance(serializer.instance, Department):
            before["reviewer_staff"] = sorted(serializer.instance.reviewer_staff.values_list("pk", flat=True))
        instance = serializer.save()
        after = snapshot(instance)
        if isinstance(instance, ReviewerCategory):
            after["reviewers"] = ReviewerCategorySerializer(instance).data["reviewers"]
        if isinstance(instance, Department):
            after["reviewer_staff"] = sorted(instance.reviewer_staff.values_list("pk", flat=True))
        record_audit(action=action, module="departments", request=request, instance=instance,
                     changes=diff(before, after))
        code = status.HTTP_201_CREATED if action == AuditLog.Action.CREATE else status.HTTP_200_OK
        return Response(serializer.data, status=code)


def get_object_or_404_serializer(kind):
    try:
        return OrganisationStructureView.serializers[kind]
    except KeyError:
        raise NotFound()
