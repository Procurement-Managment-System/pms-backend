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


# ---- Procurement sections (the dashboard design) ----


class RequestStatsSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    total_expenses = serializers.DecimalField(
        max_digits=14, decimal_places=2, required=False
    )
    approved_requests = serializers.IntegerField(required=False)
    pending_requests = serializers.IntegerField(required=False)
    rejected_requests = serializers.IntegerField(required=False)


class MonthlyExpenseSerializer(serializers.Serializer):
    month = serializers.CharField()
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)


class ExpenseAnalyticsSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    year = serializers.IntegerField()
    series = MonthlyExpenseSerializer(many=True)


class NamedAmountSerializer(serializers.Serializer):
    # Used by expense_by_department and expense_by_category.
    name = serializers.CharField(allow_null=True)
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)


class NamedAmountListSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    items = NamedAmountSerializer(many=True)


class MonthlyItemsSerializer(serializers.Serializer):
    month = serializers.CharField()
    items = serializers.IntegerField()


class MonthlyOrderOverviewSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    items_category = serializers.IntegerField()
    series = MonthlyItemsSerializer(many=True)


class TopRequesterSerializer(serializers.Serializer):
    user_id = serializers.IntegerField()
    name = serializers.CharField()
    initials = serializers.CharField()
    requests = serializers.IntegerField()
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)


class TopRequestersSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    items = TopRequesterSerializer(many=True)


class MostRequestedItemSerializer(serializers.Serializer):
    name = serializers.CharField()
    category = serializers.CharField(allow_null=True)
    requests = serializers.IntegerField()
    percent = serializers.IntegerField()


class MostRequestedItemsSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    items = MostRequestedItemSerializer(many=True)


class AverageTimeItemSerializer(serializers.Serializer):
    stage = serializers.CharField()
    average_days = serializers.FloatField(allow_null=True)


class AverageTimeSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    items = AverageTimeItemSerializer(many=True)


class DashboardSerializer(serializers.Serializer):
    stats = StatsSerializer()
    system_activity = SystemActivitySerializer()
    user_activity = UserActivitySerializer()
    system_configuration = SystemConfigurationSerializer()
    recent_admin_activity = RecentAdminActivitySerializer()
    assign_role_url = serializers.CharField(allow_null=True)
    request_stats = RequestStatsSerializer()
    expense_analytics = ExpenseAnalyticsSerializer()
    expense_by_department = NamedAmountListSerializer()
    monthly_order_overview = MonthlyOrderOverviewSerializer()
    top_requesters = TopRequestersSerializer()
    most_requested_items = MostRequestedItemsSerializer()
    expense_by_category = NamedAmountListSerializer()
    average_time = AverageTimeSerializer()


class DashboardFilterSerializer(serializers.Serializer):
    # Query params for the filter bar: GET /api/admin/dashboard/summary/?project=1&...
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    year = serializers.IntegerField(required=False, min_value=2000, max_value=2100)
    project = serializers.IntegerField(required=False)
    department = serializers.IntegerField(required=False)
    status = serializers.CharField(required=False)

    def validate(self, attrs):
        start, end = attrs.get("date_from"), attrs.get("date_to")
        if start and end and start > end:
            raise serializers.ValidationError("date_from must be before date_to.")
        return attrs


# ---- Frontend (camelCase) contract, used by FrontendAdminDashboardView ----


class FrontendDashboardStatsSerializer(serializers.Serializer):
    totalUsers = serializers.IntegerField()
    activeUsers = serializers.IntegerField()
    pendingActivation = serializers.IntegerField()
    inactiveUsers = serializers.IntegerField()
    configuredRoles = serializers.IntegerField()


class FrontendDashboardUserSerializer(serializers.Serializer):
    id = serializers.CharField()
    initials = serializers.CharField()
    name = serializers.CharField()
    role = serializers.CharField()
    email = serializers.CharField(allow_blank=True)
    status = serializers.ChoiceField(choices=["Active", "Pending", "Inactive"])
    time = serializers.CharField()
    color = serializers.ChoiceField(choices=["green", "yellow", "purple"])


class FrontendDashboardRoleSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()


class FrontendDashboardPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    label = serializers.CharField()
    value = serializers.IntegerField()


class FrontendDashboardFilterSerializer(serializers.Serializer):
    days = serializers.IntegerField(default=30, min_value=1, max_value=366)
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    module = serializers.CharField(required=False, allow_blank=True)
    status = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        start, end = attrs.get('date_from'), attrs.get('date_to')
        if bool(start) != bool(end):
            raise serializers.ValidationError('Provide both From and To dates.')
        if start and (start > end or (end - start).days >= 366):
            raise serializers.ValidationError('Select an ordered date range of at most 366 days.')
        return attrs


class FrontendDashboardRecordSerializer(serializers.Serializer):
    id = serializers.CharField()
    date = serializers.CharField()
    performedBy = serializers.CharField()
    action = serializers.CharField()
    module = serializers.CharField()
    details = serializers.CharField(allow_blank=True)
    status = serializers.CharField()


class FrontendDashboardActivitySerializer(serializers.Serializer):
    total = serializers.IntegerField()
    changePercent = serializers.IntegerField(allow_null=True)
    points = FrontendDashboardPointSerializer(many=True)
    records = FrontendDashboardRecordSerializer(many=True)


class FrontendDashboardConfigurationSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()
    value = serializers.CharField()
    status = serializers.CharField()


class FrontendDashboardNotificationSerializer(serializers.Serializer):
    id = serializers.CharField()
    message = serializers.CharField(allow_blank=True)


class FrontendDashboardWorkspaceSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()


class FrontendDashboardProfileSerializer(serializers.Serializer):
    name = serializers.CharField()
    initials = serializers.CharField(allow_blank=True)


class FrontendDashboardSerializer(serializers.Serializer):
    stats = FrontendDashboardStatsSerializer()
    users = FrontendDashboardUserSerializer(many=True)
    roles = FrontendDashboardRoleSerializer(many=True)
    activity = FrontendDashboardActivitySerializer()
    configuration = FrontendDashboardConfigurationSerializer(many=True)
    notifications = FrontendDashboardNotificationSerializer(many=True)
    workspaces = FrontendDashboardWorkspaceSerializer(many=True)
    currentWorkspaceId = serializers.CharField(allow_blank=True)
    profile = FrontendDashboardProfileSerializer()

class DepartmentDashboardQuerySerializer(serializers.Serializer):
    department = serializers.IntegerField(required=False, min_value=1)
    limit = serializers.IntegerField(required=False, default=10, min_value=1, max_value=100)


class DepartmentIdentitySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    code = serializers.CharField()
    campus = serializers.CharField(allow_blank=True)


class DepartmentBudgetSerializer(serializers.Serializer):
    department_id = serializers.IntegerField()
    managed_by = serializers.ChoiceField(choices=["budget_holder"])
    status = serializers.ChoiceField(choices=["awaiting_budget_holder", "available"])
    available = serializers.BooleanField()
    allocated = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    spent = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    remaining = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    reason = serializers.CharField()


class DepartmentRequestSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField()
    request_type = serializers.CharField(allow_blank=True)
    request_type_label = serializers.CharField(source="get_request_type_display", allow_blank=True)
    status = serializers.CharField()
    status_label = serializers.CharField(source="get_status_display")
    requester_id = serializers.IntegerField()
    requester_name = serializers.SerializerMethodField()
    requester_username = serializers.CharField(source="requester.username")
    current_level_id = serializers.IntegerField(allow_null=True)
    current_stage = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField()

    def get_requester_name(self, requisition):
        return requisition.requester.get_full_name() or requisition.requester.get_username()

    def get_current_stage(self, requisition):
        if requisition.current_level_id:
            return (
                getattr(requisition, "current_route_stage", None)
                or requisition.current_level.name
            )
        return requisition.get_status_display()


class DepartmentActivitySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    actor_id = serializers.IntegerField(allow_null=True)
    action = serializers.CharField()
    details = serializers.CharField()
    object_type = serializers.CharField()
    object_id = serializers.CharField()
    created_at = serializers.DateTimeField()


class DepartmentDashboardSerializer(serializers.Serializer):
    department = DepartmentIdentitySerializer()
    total_requests = serializers.IntegerField()
    requests_by_status = serializers.DictField(child=serializers.IntegerField())
    requests = DepartmentRequestSerializer(many=True)
    pending_approvals_count = serializers.IntegerField()
    pending_approvals = DepartmentRequestSerializer(many=True)
    budget = DepartmentBudgetSerializer()
    recent_activity = DepartmentActivitySerializer(many=True)


class FinanceBudgetFilterSerializer(serializers.Serializer):
    financial_year = serializers.IntegerField(min_value=1, required=False)
    campus = serializers.IntegerField(min_value=1, required=False)
    department = serializers.IntegerField(min_value=1, required=False)


class FinanceBudgetOptionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    is_current = serializers.BooleanField(required=False)
    campus_id = serializers.IntegerField(required=False, allow_null=True)
    campus_ids = serializers.ListField(child=serializers.IntegerField(), required=False)


class FinanceBudgetTotalsSerializer(serializers.Serializer):
    allocated = serializers.DecimalField(max_digits=24, decimal_places=2)
    committed = serializers.DecimalField(max_digits=24, decimal_places=2)
    spent = serializers.DecimalField(max_digits=24, decimal_places=2)
    remaining = serializers.DecimalField(max_digits=24, decimal_places=2)


class FinanceDepartmentBudgetSerializer(FinanceBudgetTotalsSerializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    campus = serializers.CharField(allow_blank=True)


class FinanceMonthlySpendSerializer(serializers.Serializer):
    month = serializers.CharField()
    committed = serializers.DecimalField(max_digits=24, decimal_places=2)
    spent = serializers.DecimalField(max_digits=24, decimal_places=2)


class FinanceBudgetDashboardSerializer(serializers.Serializer):
    financial_years = FinanceBudgetOptionSerializer(many=True)
    campuses = FinanceBudgetOptionSerializer(many=True)
    departments = FinanceBudgetOptionSerializer(many=True)
    summary = FinanceBudgetTotalsSerializer()
    department_budgets = FinanceDepartmentBudgetSerializer(many=True)
    monthly_spend = FinanceMonthlySpendSerializer(many=True)
    calculation_basis = serializers.CharField()
