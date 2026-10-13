from rest_framework import serializers

from .models import ReportRun, ReportType


class ReportGenerateSerializer(serializers.Serializer):
    report_type = serializers.ChoiceField(choices=ReportType.choices)
    date_from = serializers.DateField(required=False, allow_null=True)
    date_to = serializers.DateField(required=False, allow_null=True)
    module = serializers.CharField(required=False, allow_blank=False, max_length=100)
    action = serializers.CharField(required=False, allow_blank=False, max_length=32)

    def validate(self, attrs):
        date_from = attrs.get("date_from")
        date_to = attrs.get("date_to")
        if date_from and date_to and date_from > date_to:
            raise serializers.ValidationError(
                {"date_to": "The end date must be on or after the start date."}
            )
        if attrs.get("report_type") != ReportType.SYSTEM_ACTIVITY:
            for field in ("module", "action"):
                if field in attrs:
                    raise serializers.ValidationError(
                        {field: "This filter is only available for system activity reports."}
                    )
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
            "record_count",
            "is_truncated",
            "generated_by",
            "generated_at",
        ]
        read_only_fields = fields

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
    filters = serializers.ListField(child=serializers.CharField())
    export_formats = serializers.ListField(child=serializers.CharField())


class ReportRunPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = ReportRunListSerializer(many=True)
