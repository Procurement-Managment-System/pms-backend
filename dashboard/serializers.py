from rest_framework import serializers


class _SectionSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    total = serializers.IntegerField()
    list_url = serializers.CharField(allow_null=True)


class UsersSectionSerializer(_SectionSerializer):
    active = serializers.IntegerField()
    inactive = serializers.IntegerField()


class StatusSectionSerializer(_SectionSerializer):
    by_status = serializers.DictField(child=serializers.IntegerField())


class AlertsSectionSerializer(_SectionSerializer):
    unread = serializers.IntegerField()


class ActivityItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    action = serializers.CharField()
    created_at = serializers.DateTimeField()


class ActivitySectionSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    items = ActivityItemSerializer(many=True)
    list_url = serializers.CharField(allow_null=True)


class DashboardSerializer(serializers.Serializer):
    users = UsersSectionSerializer()
    requests = StatusSectionSerializer()
    suppliers = StatusSectionSerializer()
    alerts = AlertsSectionSerializer()
    recent_activity = ActivitySectionSerializer()