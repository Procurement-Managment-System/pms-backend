"""Documented report API with explicit request handling.

Administrators use the system reports. Department report access is restricted
to authorized report owners; Reviewers cannot access department or budget reports.
"""

import csv
import json

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.text import slugify
from django.utils.timezone import localtime
from django.core.serializers.json import DjangoJSONEncoder
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from departments.models import Department

from .models import DEPARTMENT_REPORT_TYPES, ReportRun, ReportType
from .serializers import (
    ReportGenerateSerializer,
    ReportRunListSerializer,
    ReportRunPageSerializer,
    ReportRunSerializer,
    ReportTypeSerializer,
)
from .services import REPORT_CATALOG, build_report


def current_user(request):
    # TEMPORARY: authentication is switched off, so fall back to the first
    # active user. Remove this and go back to request.user when auth is connected.
    if request.user.is_authenticated:
        return request.user
    return get_user_model().objects.filter(is_active=True).order_by("id").first()


def _is_admin(user):
    return user is not None and (user.is_staff or user.is_superuser)


def _is_reviewer(user):
    return bool(user and user.is_authenticated and user.groups.filter(name__iexact="Reviewer").exists())


def _administrators_only(request, report_type):
    """True when a signed-in user who is not an administrator asks for a system report.

    The system reports stay with administrators; department report owners only
    get reports they are authorized to access. While authentication is off nobody is signed in,
    so nothing is refused.
    """
    if report_type in DEPARTMENT_REPORT_TYPES:
        return False
    return request.user.is_authenticated and not _is_admin(request.user)


def _visible_runs(request):
    """The saved reports the caller may open.

    A department report belongs to the user who generated it
    (administrators see them all). The system reports are for administrators.
    """
    runs = ReportRun.objects.select_related("generated_by")
    user = current_user(request)
    if request.user.is_authenticated:
        if _is_admin(user):
            return runs
        if _is_reviewer(user):
            return runs.none()
        return runs.filter(report_type__in=DEPARTMENT_REPORT_TYPES, generated_by=user)

    # TEMPORARY: authentication is off, so the system reports stay visible to
    # everyone, as before; department reports still belong to their owner.
    system_types = [
        value for value in ReportType.values if value not in DEPARTMENT_REPORT_TYPES
    ]
    scope = Q(report_type__in=system_types)
    if user is not None:
        scope |= Q(generated_by=user)
    return runs.filter(scope)


def _resolve_department(user, requested_id):
    """Return ``(department, error_response)`` for a department report."""
    if user is None:
        return None, Response(
            {"detail": "Only an authorized department report owner can generate department reports."},
            status=status.HTTP_403_FORBIDDEN,
        )

    if _is_reviewer(user):
        return None, Response(
            {"detail": "Reviewers cannot access department reports."},
            status=status.HTTP_403_FORBIDDEN,
        )

    own = Department.objects.filter(head=user).first()
    if _is_admin(user):
        if requested_id is None:
            if own is not None:
                return own, None
            return None, Response(
                {"department": ["Choose a department for this report."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        department = Department.objects.filter(pk=requested_id).first()
        if department is None:
            return None, Response(
                {"detail": "Department not found."}, status=status.HTTP_404_NOT_FOUND
            )
        return department, None

    # A report owner only gets the department assigned to their account.
    if own is None:
        return None, Response(
            {"detail": "Only an authorized department report owner can generate department reports."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return own, None


def _storable_filters(filters):
    """The filters as JSON-safe values (dates become ISO strings)."""
    return {
        key: value.isoformat() if hasattr(value, "isoformat") else value
        for key, value in filters.items()
    }


class ReportTypeListView(APIView):
    """List report options and the filters and export formats they support."""

    permission_classes = [AllowAny]  # NOTE: Change to IsAuthenticated before wider deployment.

    @extend_schema(
        tags=["Reports"],
        summary="List available reports",
        operation_id="reports_types_list",
        description=(
            "Returns report choices, available filters, and supported export "
            "formats. Each report has an audience: administrator reports are "
            "for administrators, department reports for authorized report owners."
        ),
        responses=ReportTypeSerializer(many=True),
    )
    def get(self, request):
        """GET: provide the report catalog so the frontend can build its selector."""
        types = [
            {**item, "export_formats": ["csv", "json"]}
            for item in REPORT_CATALOG
        ]
        serializer = ReportTypeSerializer(types, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class ReportListCreateView(APIView):
    """List generated reports or synchronously generate a new snapshot."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Reports"],
        summary="List generated reports",
        operation_id="reports_list",
        description=(
            "Administrators see every generated report. Report owners see only "
            "the department reports they generated."
        ),
        parameters=[OpenApiParameter("page", int, description="Page number.")],
        responses=ReportRunPageSerializer,
    )
    def get(self, request):
        """GET: paginate report history without returning every saved result."""
        runs = _visible_runs(request)
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(runs, request, view=self)
        serializer = ReportRunListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    @extend_schema(
        tags=["Reports"],
        summary="Generate a report",
        operation_id="reports_generate",
        description=(
            "Validates the selected report and filters, builds a bounded snapshot "
            "from existing project data, saves it for later export, and records the action. "
            "Department reports are built for the report owner's assigned department; "
            "an administrator names one with the department filter."
        ),
        request=ReportGenerateSerializer,
        responses={
            201: ReportRunSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
    )
    def post(self, request):
        """POST: validate options, build/save the snapshot, audit, and return it."""
        # 1. Validate the requested report and its filters.
        request_serializer = ReportGenerateSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        filters = dict(request_serializer.validated_data)
        report_type = filters["report_type"]
        user = current_user(request)

        # 2. System reports are for administrators; department reports are
        #    built for the report owner's assigned department.
        if _administrators_only(request, report_type):
            return Response(
                {"detail": "Only administrators can generate this report."},
                status=status.HTTP_403_FORBIDDEN,
            )
        department = None
        if report_type in DEPARTMENT_REPORT_TYPES:
            department, error = _resolve_department(user, filters.get("department"))
            if error is not None:
                return error

        # 3. Query only the report's explicitly supported project data sources.
        columns, rows, is_truncated = build_report(report_type, filters, department)
        catalog_entry = next(item for item in REPORT_CATALOG if item["report_type"] == report_type)
        title = catalog_entry["name"]
        stored_filters = _storable_filters(filters)
        if department is not None:
            title = f"{title} - {department.name}"
            stored_filters["department"] = department.pk
            stored_filters["department_name"] = department.name

        # 4. Save the generated snapshot and its metadata atomically.
        with transaction.atomic():
            report = ReportRun.objects.create(
                report_type=report_type,
                title=title,
                filters=stored_filters,
                columns=columns,
                results=rows,
                record_count=len(rows),
                is_truncated=is_truncated,
                generated_by=user,
            )

            # 5. Record generation in the system audit trail.
            record_audit(
                action=AuditLog.Action.VIEW,
                module="reports",
                request=request,
                instance=report,
                details=f"Generated {title} report with {len(rows)} records.",
            )

        # 6. Return the saved report snapshot so the frontend can display/export it.
        response_serializer = ReportRunSerializer(report)
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)


class ReportDetailView(APIView):
    """Return one previously generated report snapshot."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get_report(self, request, pk):
        return get_object_or_404(_visible_runs(request), pk=pk)

    @extend_schema(
        tags=["Reports"],
        summary="Get a generated report",
        operation_id="reports_retrieve",
        responses=ReportRunSerializer,
    )
    def get(self, request, pk):
        """GET: load the saved snapshot by ID and serialize its results."""
        report = self.get_report(request, pk)
        return Response(ReportRunSerializer(report).data, status=status.HTTP_200_OK)


class ReportExportView(APIView):
    """Download a generated report as CSV or JSON."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Reports"],
        summary="Export a generated report",
        operation_id="reports_export",
        parameters=[
            OpenApiParameter(
                "export_format", str, required=True, enum=["csv", "json"],
                description="File format to download.",
            )
        ],
        responses={200: OpenApiTypes.BINARY, 400: None, 404: None},
    )
    def get(self, request, pk):
        """GET: validate format, render the saved data, audit, and return a download."""
        # 1. Find the report; return HTTP 404 if its ID does not exist or
        #    belongs to someone else's department report.
        report = get_object_or_404(_visible_runs(request), pk=pk)

        # 2. Accept only formats advertised by the report catalog.
        export_format = request.query_params.get("export_format", "").strip().lower()
        if export_format not in {"csv", "json"}:
            error = serializers.ValidationError(
                {"export_format": 'Choose a supported export format: "csv" or "json".'}
            )
            return Response(error.detail, status=status.HTTP_400_BAD_REQUEST)

        # 3. Render the stored snapshot (the export matches what was generated).
        filename = f"{slugify(report.title) or 'report'}-{report.pk}.{export_format}"
        if export_format == "json":
            payload = {
                "id": report.pk,
                "report_type": report.report_type,
                "title": report.title,
                "status": report.status,
                "filters": report.filters,
                "columns": report.columns,
                "results": report.results,
                "record_count": report.record_count,
                "is_truncated": report.is_truncated,
                "generated_at": localtime(report.generated_at).isoformat(),
                "generated_by": report.generated_by.get_username() if report.generated_by_id else None,
            }
            response = HttpResponse(
                json.dumps(payload, cls=DjangoJSONEncoder, ensure_ascii=False, indent=2),
                content_type="application/json; charset=utf-8",
            )
        else:
            response = HttpResponse(content_type="text/csv; charset=utf-8")
            response.write("\ufeff")  # Excel recognizes UTF-8 accented/non-English text.
            writer = csv.DictWriter(response, fieldnames=report.columns, extrasaction="ignore")
            writer.writeheader()
            for row in report.results:
                writer.writerow({
                    key: _csv_value(value)
                    for key, value in row.items()
                })

        # 4. Mark the export in audit history and set a safe download filename.
        record_audit(
            action=AuditLog.Action.VIEW,
            module="reports",
            request=request,
            instance=report,
            details=f"Exported generated report as {export_format.upper()}.",
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


def _csv_value(value):
    """Render a cell and neutralize spreadsheet formula prefixes in text."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, cls=DjangoJSONEncoder, ensure_ascii=False)
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return f"'{value}"
    return value
