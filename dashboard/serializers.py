from rest_framework import serializers


class StatsSerializer(serializers.Serializer):
    total_users = serializers.IntegerField()
    active_users = serializers.IntegerField()
    pending_activation = serializers.IntegerField()
    inactive_users = serializers.IntegerField()
    configured_roles = serializers.IntegerField(allow_null=True)
    users_url = serializers.CharField(allow_null=True)
    roles_url = serializers.CharField(allow_null=True)


class ActivityPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    count = serializers.IntegerField()


class SystemActivitySerializer(serializers.Serializer):
    available = serializers.BooleanField()
    days = serializers.IntegerField()
    total = serializers.IntegerField()
    previous_total = serializers.IntegerField()
    change_percent = serializers.IntegerField(allow_null=True)
    series = ActivityPointSerializer(many=True)
    list_url = serializers.CharField(allow_null=True)


class UserActivityItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    initials = serializers.CharField()
    email = serializers.CharField()
    role = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(choices=["active", "pending", "inactive"])
    last_seen = serializers.DateTimeField()


class UserActivitySerializer(serializers.Serializer):
    available = serializers.BooleanField()
    items = UserActivityItemSerializer(many=True)
    list_url = serializers.CharField(allow_null=True)


class SystemConfigurationSerializer(serializers.Serializer):
    approval_matrix_enabled = serializers.BooleanField(allow_null=True)
    active_delegations = serializers.IntegerField(allow_null=True)
    active_notification_rules = serializers.IntegerField(allow_null=True)
    campuses = serializers.IntegerField(allow_null=True)
    system_version = serializers.CharField(allow_null=True)


class AdminActivityItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    created_at = serializers.DateTimeField()
    performed_by = serializers.CharField(allow_null=True)
    action = serializers.CharField()
    module = serializers.CharField()
    details = serializers.CharField(allow_blank=True, allow_null=True)
    status = serializers.CharField()


class RecentAdminActivitySerializer(serializers.Serializer):
    available = serializers.BooleanField()
    items = AdminActivityItemSerializer(many=True)
    list_url = serializers.CharField(allow_null=True)


class DashboardSerializer(serializers.Serializer):
    stats = StatsSerializer()
    system_activity = SystemActivitySerializer()
    user_activity = UserActivitySerializer()
    system_configuration = SystemConfigurationSerializer()
    recent_admin_activity = RecentAdminActivitySerializer()
    assign_role_url = serializers.CharField(allow_null=True)