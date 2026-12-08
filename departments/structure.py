from django.contrib.auth import get_user_model
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.exceptions import MethodNotAllowed, NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from core.permissions import IsStrictSystemAdmin, is_auditor
from suppliers.models import SupplierAccount

from .models import Department, PhysicalCampus, ReviewerAssignment, School, Section


class PhysicalCampusSerializer(serializers.ModelSerializer):
    class Meta:
        model = PhysicalCampus
        fields = ("id", "name")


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


class OrganisationStructureView(APIView):
    permission_classes = [IsStrictSystemAdmin]
    serializers = {
        "physical-campuses": PhysicalCampusSerializer,
        "schools": SchoolCampusSerializer,
        "sections": SectionSerializer,
        "reviewers": ReviewerSerializer,
    }

    def get(self, request, kind, pk=None):
        serializer = get_object_or_404_serializer(kind)
        if pk is not None:
            return Response(serializer(get_object_or_404(serializer.Meta.model, pk=pk)).data)
        return Response(serializer(serializer.Meta.model.objects.all(), many=True).data)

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
        if kind != "reviewers" or pk is None:
            raise MethodNotAllowed("DELETE")
        instance = get_object_or_404(ReviewerAssignment.objects.select_for_update(), pk=pk)
        record_audit(action=AuditLog.Action.DELETE, module="departments", request=request, instance=instance)
        instance.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def save_record(request, serializer, action):
        serializer.is_valid(raise_exception=True)
        before = snapshot(serializer.instance) if serializer.instance else {}
        instance = serializer.save()
        record_audit(action=action, module="departments", request=request, instance=instance,
                     changes=diff(before, snapshot(instance)))
        code = status.HTTP_201_CREATED if action == AuditLog.Action.CREATE else status.HTTP_200_OK
        return Response(serializer.data, status=code)


def get_object_or_404_serializer(kind):
    try:
        return OrganisationStructureView.serializers[kind]
    except KeyError:
        raise NotFound()
