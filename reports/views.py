"""Documented report API with explicit request handling.

Administrators use the system reports. A Department Head generates and
downloads the department reports (DH-010) for their own department.
"""

import csv
import json
from wsgiref import types

from django.db import transaction
from django.db.migrations import serializer
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.text import slugify
from django.utils.timezone import localtime
from django.core.serializers.json import DjangoJSONEncoder
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import serializers, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import CanAccessAudit, CanAccessFinance, IsInternalUser, IsNotStoreManager, is_auditor


from audit.models import AuditLog
from audit.services import record_audit
from core.temp_auth import current_user
from departments.models import Department
from requisitions.services import is_budget_holder, budget_holder_departments

from .models import AUDITOR_REPORT_TYPES, DEPARTMENT_REPORT_TYPES, ReportRun, ReportType

from .models import (
    FINANCE_REPORT_TYPES,
)

from .serializers import (
    ReportGenerateSerializer,
    ReportRunListSerializer,
    ReportRunPageSerializer,
    ReportRunSerializer,
    ReportTypeSerializer,
)
from .services import (
    MAX_REPORT_ROWS, REPORT_CATALOG, REPORT_EXPORT_FORMATS, build_report, build_report_summary,
    consumption_filters, consumption_snapshot,
)

def _is_admin(user):
    return user is not None and (user.is_staff or user.is_superuser)


def _administrators_only(request, report_type):
    """Check whether the caller is authorized for the requested report."""

    user = request.user

    if not user.is_authenticated or not user.is_active:
        return True

    if _is_admin(user):
        return False
    if is_auditor(user):
        return report_type not in AUDITOR_REPORT_TYPES

    if report_type in FINANCE_REPORT_TYPES:
        return not CanAccessFinance().has_permission(request, None)

    if report_type in DEPARTMENT_REPORT_TYPES:
        return False

    return True


def _visible_runs(request):
    """Return only report snapshots the caller is authorized to access."""

    runs = ReportRun.objects.select_related("generated_by")
    user = request.user

    if not user.is_authenticated or not user.is_active:
        return runs.none()

    if _is_admin(user):
        return runs
    if is_auditor(user):
        return runs.filter(report_type__in=AUDITOR_REPORT_TYPES)

    department_runs = Q(report_type__in=DEPARTMENT_REPORT_TYPES, generated_by=user)
    if is_budget_holder(user):
        centres = list(user.owned_cost_centers.filter(
            is_active=True, department__is_active=True,
        ).values_list("pk", flat=True))
        department_runs &= Q(
            filters__budget_holder=user.pk, filters__budget_cost_centres__contained_by=centres,
        )
    if CanAccessFinance().has_permission(request, None):
        return runs.filter(
            Q(report_type__in=FINANCE_REPORT_TYPES)
            | department_runs
        )

    return runs.filter(department_runs)


def _resolve_department(user, requested_id):
    """Return ``(department, error_response)`` for a department report."""
    if user is None:
        return None, Response(
            {"detail": "Only a Department Head can generate department reports."},
            status=status.HTTP_403_FORBIDDEN,
        )

    if is_budget_holder(user) and not _is_admin(user):
        departments = budget_holder_departments(user)
        if requested_id is not None:
            department = departments.filter(pk=requested_id).first()
            if department:
                return department, None
            return None, Response({"detail": "Choose a department assigned to you."}, status=403)
        choices = list(departments[:2])
        if len(choices) == 1:
            return choices[0], None
        return None, Response({"department": "Choose one of your assigned departments."}, status=400)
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

    # A Department Head only ever gets their own department.
    if own is None:
        return None, Response(
            {"detail": "Only a Department Head can generate department reports."},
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

    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager]

    @extend_schema(
        tags=["Reports"],
        summary="List available reports",
        operation_id="reports_types_list",
        description=(
            "Returns report choices, available filters, and supported export "
            "formats. The audience identifies administrator, department_head, "
            "and finance report types. Finance report types require Finance access. "
            "Report generation applies the authorization rules for the selected type."
        ),
        responses=ReportTypeSerializer(many=True),
    )
    def get(self, request):
        """Return only report options available to the caller."""

        user = request.user

        if not user.is_authenticated or not user.is_active:
            allowed_types = set()
        elif _is_admin(user):
            allowed_types = set(ReportType.values)
        elif is_auditor(user):
            allowed_types = set(AUDITOR_REPORT_TYPES)
        elif is_budget_holder(user):
            allowed_types = set(DEPARTMENT_REPORT_TYPES)
        else:
            # Preserve the existing catalogue for authenticated users.
            # Actual generation remains protected by _administrators_only().
            allowed_types = set(ReportType.values) - {*FINANCE_REPORT_TYPES, ReportType.CONSUMPTION}

        if CanAccessFinance().has_permission(request, self) and not is_auditor(user):
            allowed_types.update(FINANCE_REPORT_TYPES)
        types = [
            {**item, "export_formats": REPORT_EXPORT_FORMATS}
            for item in REPORT_CATALOG
            if item["report_type"] in allowed_types
        ]

        serializer = ReportTypeSerializer(types, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

class ReportListCreateView(APIView):
    """List generated reports or synchronously generate a new snapshot."""

    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager]

    @extend_schema(
        tags=["Reports"],
        summary="List generated reports",
        operation_id="reports_list",
        description=(
            "Administrators see every generated report. A Department Head sees "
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
            "Department reports are built for the Department Head's own department; "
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
        #    built for one department (the Department Head's own).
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

        report = save_report_run(request, report_type, filters, user, department)
        return Response(ReportRunSerializer(report).data, status=status.HTTP_201_CREATED)


def save_report_run(request, report_type, filters, user, department=None):
    """Persist and audit a report through either API surface."""
    holder = None
    if department is not None and is_budget_holder(user) and not (_is_admin(user) or is_auditor(user)):
        holder = user
    if report_type == ReportType.CONSUMPTION:
        filters = consumption_filters(filters)
        columns, rows, summary = consumption_snapshot(filters)
        is_truncated = len(rows) > MAX_REPORT_ROWS
        rows = rows[:MAX_REPORT_ROWS]
    else:
        columns, rows, is_truncated = build_report(report_type, filters, department, holder=holder)
        summary = build_report_summary(report_type, filters)

    title = next(item["name"] for item in REPORT_CATALOG if item["report_type"] == report_type)
    stored_filters = _storable_filters(filters)
    if department is not None:
        title = f"{title} - {department.name}"
        stored_filters["department"] = department.pk
        stored_filters["department_name"] = department.name
    if holder is not None:
        stored_filters["budget_holder"] = holder.pk
        stored_filters["budget_cost_centres"] = list(holder.owned_cost_centers.filter(
            department=department, is_active=True,
        ).order_by("pk").values_list("pk", flat=True))

    with transaction.atomic():
        report = ReportRun.objects.create(
            report_type=report_type, title=title, filters=stored_filters, columns=columns,
            results=rows, record_count=len(rows), is_truncated=is_truncated,
            generated_by=user, summary=summary,
        )
        record_audit(
            action=AuditLog.Action.VIEW, module="reports", request=request, instance=report,
            details=f"Generated {title} report with {len(rows)} records.",
        )
    return report


class ReportDetailView(APIView):
    """Return one previously generated report snapshot."""

    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager]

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

    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager]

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
        if export_format not in REPORT_EXPORT_FORMATS:
            error = serializers.ValidationError(
                {"export_format": 'Choose a supported export format: "csv" or "json".'}
            )
            return Response(error.detail, status=status.HTTP_400_BAD_REQUEST)

        return export_report_response(request, report, export_format)


def export_report_response(request, report, export_format):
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
        if report.report_type == ReportType.CONSUMPTION:
            payload["summary"] = report.summary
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
