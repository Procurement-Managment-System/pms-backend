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
    email = serializers.CharField(allow_blank=True)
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


class FrontendDashboardUserSerializer(serializers.Serializer):
    id = serializers.CharField()
    initials = serializers.CharField()
    name = serializers.CharField()
    role = serializers.CharField()
    email = serializers.CharField(allow_blank=True)
    status = serializers.ChoiceField(choices=["Active", "Pending", "Inactive"])
    time = serializers.CharField()
    color = serializers.ChoiceField(choices=["green", "yellow", "purple"])


class FrontendDashboardActivityPointSerializer(serializers.Serializer):
    label = serializers.CharField()
    value = serializers.IntegerField(min_value=0)


class FrontendDashboardActivityRecordSerializer(serializers.Serializer):
    id = serializers.CharField()
    date = serializers.CharField()
    performedBy = serializers.CharField()
    action = serializers.CharField()
    module = serializers.CharField()
    details = serializers.CharField(allow_blank=True)
    status = serializers.CharField()


class FrontendDashboardActivitySerializer(serializers.Serializer):
    total = serializers.IntegerField(min_value=0)
    changePercent = serializers.IntegerField(allow_null=True)
    points = FrontendDashboardActivityPointSerializer(many=True)
    records = FrontendDashboardActivityRecordSerializer(many=True)


class FrontendDashboardConfigurationSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()
    value = serializers.CharField()
    status = serializers.ChoiceField(choices=["success", "warning", "inactive"])


class FrontendDashboardNamedItemSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()


class FrontendDashboardNotificationSerializer(serializers.Serializer):
    id = serializers.CharField()
    message = serializers.CharField()


class FrontendDashboardProfileSerializer(serializers.Serializer):
    name = serializers.CharField()
    initials = serializers.CharField()


class FrontendDashboardStatsSerializer(serializers.Serializer):
    totalUsers = serializers.IntegerField(min_value=0)
    activeUsers = serializers.IntegerField(min_value=0)
    pendingActivation = serializers.IntegerField(min_value=0)
    inactiveUsers = serializers.IntegerField(min_value=0)
    configuredRoles = serializers.IntegerField(min_value=0)


class FrontendDashboardSerializer(serializers.Serializer):
    """Dashboard response shape currently consumed by the frontend adapter."""

    stats = FrontendDashboardStatsSerializer()
    users = FrontendDashboardUserSerializer(many=True)
    roles = FrontendDashboardNamedItemSerializer(many=True)
    activity = FrontendDashboardActivitySerializer()
    configuration = FrontendDashboardConfigurationSerializer(many=True)
    notifications = FrontendDashboardNotificationSerializer(many=True)
    workspaces = FrontendDashboardNamedItemSerializer(many=True)
    currentWorkspaceId = serializers.CharField(allow_blank=True)
    profile = FrontendDashboardProfileSerializer()
