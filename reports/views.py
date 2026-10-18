"""Documented administrator report API with explicit request handling."""

import csv
import json

from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.text import slugify
from django.utils.timezone import localtime
from django.core.serializers.json import DjangoJSONEncoder
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import serializers, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit

from .models import ReportRun
from .serializers import (
    ReportGenerateSerializer,
    ReportRunListSerializer,
    ReportRunPageSerializer,
    ReportRunSerializer,
    ReportTypeSerializer,
)
from .services import REPORT_CATALOG, build_report


class ReportTypeListView(APIView):
    """List report options and the filters and export formats they support."""

    permission_classes = [AllowAny]  # NOTE: Change to IsSystemAdmin before wider deployment.

    @extend_schema(
        tags=["Reports"],
        summary="List available reports",
        operation_id="reports_types_list",
        description="Returns report choices, available filters, and supported export formats.",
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

    permission_classes = [AllowAny]  # NOTE: Change to IsSystemAdmin before wider deployment.

    @extend_schema(
        tags=["Reports"],
        summary="List generated reports",
        operation_id="reports_list",
        parameters=[OpenApiParameter("page", int, description="Page number.")],
        responses=ReportRunPageSerializer,
    )
    def get(self, request):
        """GET: paginate report history without returning every saved result."""
        runs = ReportRun.objects.select_related("generated_by").all()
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
            "from existing project data, saves it for later export, and records the action."
        ),
        request=ReportGenerateSerializer,
        responses={201: ReportRunSerializer},
    )
    def post(self, request):
        """POST: validate options, build/save the snapshot, audit, and return it."""
        # 1. Validate the requested report and date/module/action filters.
        request_serializer = ReportGenerateSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        filters = dict(request_serializer.validated_data)
        report_type = filters["report_type"]

        # 2. Query only the report's explicitly supported project data sources.
        columns, rows, is_truncated = build_report(report_type, filters)
        catalog_entry = next(item for item in REPORT_CATALOG if item["report_type"] == report_type)

        # 3. Save the generated snapshot and its metadata atomically.
        with transaction.atomic():
            report = ReportRun.objects.create(
                report_type=report_type,
                title=catalog_entry["name"],
                filters=filters,
                columns=columns,
                results=rows,
                record_count=len(rows),
                is_truncated=is_truncated,
                generated_by=request.user,
            )

            # 4. Record generation in the system audit trail for administrators.
            record_audit(
                action=AuditLog.Action.VIEW,
                module="reports",
                request=request,
                instance=report,
                details=f"Generated {catalog_entry['name']} report with {len(rows)} records.",
            )

        # 5. Return the saved report snapshot so the frontend can display/export it.
        response_serializer = ReportRunSerializer(report)
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)


class ReportDetailView(APIView):
    """Return one previously generated report snapshot."""

    permission_classes = [AllowAny]  # NOTE: Change to IsSystemAdmin before wider deployment.

    def get_report(self, pk):
        return get_object_or_404(ReportRun.objects.select_related("generated_by"), pk=pk)

    @extend_schema(
        tags=["Reports"],
        summary="Get a generated report",
        operation_id="reports_retrieve",
        responses=ReportRunSerializer,
    )
    def get(self, request, pk):
        """GET: load the saved snapshot by ID and serialize its results."""
        report = self.get_report(pk)
        return Response(ReportRunSerializer(report).data, status=status.HTTP_200_OK)


class ReportExportView(APIView):
    """Download a generated report as CSV or JSON."""

    permission_classes = [AllowAny]  # NOTE: Change to IsSystemAdmin before wider deployment.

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
        # 1. Find the report; return HTTP 404 if its ID does not exist.
        report = get_object_or_404(ReportRun.objects.select_related("generated_by"), pk=pk)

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