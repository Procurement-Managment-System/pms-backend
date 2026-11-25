from drf_spectacular.utils import extend_schema_field, inline_serializer
from rest_framework import serializers

from requisitions.models import Requisition

from .models import AUDITOR_REPORT_TYPES, DEPARTMENT_REPORT_TYPES, ReportRun, ReportType
from .services import REPORT_EXPORT_FORMATS, consumption_filters


class ConsumptionFilterSerializer(serializers.Serializer):
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    department = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    stock_item = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    catalogue_item = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)

    def validate(self, attrs):
        return consumption_filters(attrs)


class ConsumptionRequestSerializer(ConsumptionFilterSerializer):
    format = serializers.ChoiceField(choices=REPORT_EXPORT_FORMATS, required=False)


class ConsumptionQuantitySerializer(serializers.Serializer):
    quantity = serializers.IntegerField()
    value = serializers.CharField()


class ConsumptionDepartmentSerializer(ConsumptionQuantitySerializer):
    department_id = serializers.IntegerField()
    department = serializers.CharField()


class ConsumptionItemSerializer(ConsumptionQuantitySerializer):
    stock_item = serializers.IntegerField()
    item_name = serializers.CharField()
    unit = serializers.CharField()


class ConsumptionPeriodSerializer(serializers.Serializer):
    date_from = serializers.DateField()
    date_to = serializers.DateField()


class ConsumptionResponseSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    period = ConsumptionPeriodSerializer()
    total = ConsumptionQuantitySerializer()
    by_department = ConsumptionDepartmentSerializer(many=True)
    by_item = ConsumptionItemSerializer(many=True)


class ReportGenerateSerializer(serializers.Serializer):
    report_type = serializers.ChoiceField(choices=ReportType.choices)
    date_from = serializers.DateField(required=False, allow_null=True)
    date_to = serializers.DateField(required=False, allow_null=True)
    module = serializers.CharField(required=False, allow_blank=False, max_length=100)
    action = serializers.CharField(required=False, allow_blank=False, max_length=32)
    # Department reports (DH-010). A Department Head always gets their own
    # department; an administrator names one with ``department``.
    department = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    stock_item = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    catalogue_item = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    supplier = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    committee_member = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    financial_year = serializers.IntegerField(required=False, min_value=1)
    status = serializers.ChoiceField(choices=Requisition.Status.choices, required=False)
    exception_type = serializers.CharField(required=False, max_length=100)
    finding_area = serializers.CharField(required=False, max_length=100)

    def validate(self, attrs):
        date_from = attrs.get("date_from")
        date_to = attrs.get("date_to")
        report_type = attrs.get("report_type")
        if date_from and date_to and date_from > date_to:
            raise serializers.ValidationError(
                {"date_to": "The end date must be on or after the start date."}
            )
        if report_type not in (ReportType.SYSTEM_ACTIVITY, ReportType.PROCUREMENT_ACTIVITY, ReportType.AUDITOR_TRAIL):
            for field in ("module", "action"):
                if field in attrs:
                    raise serializers.ValidationError(
                        {field: "This filter is only available for system activity and procurement activity reports."}
                    )
        if report_type != ReportType.EVALUATION_RECOMMENDATION:
            for field in ("supplier", "committee_member"):
                if field in attrs:
                    raise serializers.ValidationError(
                        {field: "This filter is only available for evaluation recommendation reports."}
                    )
        if report_type != ReportType.CONSUMPTION:
            for field in ("stock_item", "catalogue_item"):
                if field in attrs:
                    raise serializers.ValidationError({field: "This filter is only available for consumption reports."})
        if report_type not in AUDITOR_REPORT_TYPES:
            for field in ("exception_type", "finding_area"):
                if field in attrs:
                    raise serializers.ValidationError({field: "This filter is only available for audit reports."})
        if report_type not in DEPARTMENT_REPORT_TYPES:
            for field in ("department", "financial_year", "status"):
                if field in attrs and (field != "department" or report_type != ReportType.CONSUMPTION):
                    raise serializers.ValidationError(
                        {field: "This filter is only available for department reports."}
                    )
        else:
            if "financial_year" in attrs and report_type != ReportType.DEPARTMENT_SPENDING:
                raise serializers.ValidationError(
                    {"financial_year": "This filter is only available for the department spending report."}
                )
            if "status" in attrs and report_type == ReportType.DEPARTMENT_SPENDING:
                raise serializers.ValidationError(
                    {"status": "This filter is not available for the department spending report."}
                )
        if report_type == ReportType.CONSUMPTION:
            return consumption_filters(attrs)
        return attrs


class ReportRunSerializer(serializers.ModelSerializer):
    generated_by = serializers.SerializerMethodField()
    report_type_label = serializers.CharField(source="get_report_type_display", read_only=True)

    class Meta:
        model = ReportRun
        fields = [
            "id",
            "report_type",
            "report_type_label",
            "title",
            "status",
            "filters",
            "columns",
            "results",
            "summary",
            "record_count",
            "is_truncated",
            "generated_by",
            "generated_at",
        ]
        read_only_fields = fields

    @extend_schema_field(inline_serializer(
        name="ReportAuthor",
        allow_null=True,
        fields={"id": serializers.IntegerField(), "username": serializers.CharField()},
    ))
    def get_generated_by(self, report):
        if report.generated_by is None:
            return None
        return {
            "id": report.generated_by_id,
            "username": report.generated_by.get_username(),
        }


class ReportRunListSerializer(serializers.ModelSerializer):
    report_type_label = serializers.CharField(source="get_report_type_display", read_only=True)
    generated_by_username = serializers.CharField(
        source="generated_by.get_username", read_only=True, allow_null=True
    )

    class Meta:
        model = ReportRun
        fields = [
            "id",
            "report_type",
            "report_type_label",
            "title",
            "status",
            "filters",
            "record_count",
            "is_truncated",
            "generated_by_username",
            "generated_at",
        ]
        read_only_fields = fields


class ReportTypeSerializer(serializers.Serializer):
    report_type = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField()
    # Who the report is for: "administrator" or "department_head".
    audience = serializers.CharField()
    filters = serializers.ListField(child=serializers.CharField())
    export_formats = serializers.ListField(child=serializers.CharField())


class ReportRunPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = ReportRunListSerializer(many=True)
