"""Read approved item budgets within the viewer's budget authority."""
from django.db.models import Q
from django.db.models import Sum
from configuration.services import organisation_today
from calendar import monthrange
from decimal import Decimal
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from core.permissions import IsActiveUser, IsInternalUser, IsNotStoreManager, acts_as_admin
from .models import BudgetItem, FinancialPeriod
from audit.services import record_audit


def visible_items(user):
    from requisitions.services import is_budget_holder
    from .budget_documents import CFO, FINANCE, has_role

    items = BudgetItem.objects.select_related(
        "line__allocation__financial_year", "line__allocation__cost_center__department",
        "school", "section", "catalogue_item", "category",
    )
    if acts_as_admin(user) or has_role(user, FINANCE) or has_role(user, CFO):
        return items
    if is_budget_holder(user):
        return items.filter(
            Q(school__owner=user)
            | Q(shared_department=True, line__allocation__cost_center__department__campuses__owner=user),
            Q(line__allocation__cost_center__owner=user) | Q(line__allocation__cost_center__owner__isnull=True),
            line__allocation__cost_center__is_active=True,
            line__allocation__cost_center__department__is_active=True,
        ).distinct()
    from .reviewer_budget_scope import reviewer_budget_scope

    from departments.reviewers import reviewer_scopes
    assignments = list(reviewer_scopes(user))
    headed = user.groups.filter(name__iregex=r"^department[ _-]head$").exists()
    if assignments or headed:
        scope = reviewer_budget_scope(assignments)
        if headed:
            scope |= Q(line__allocation__cost_center__department__head=user)
        return items.filter(scope)
    raise PermissionDenied("Budget access is required.")


class BudgetItemRowSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    school = serializers.CharField()
    school_id = serializers.IntegerField()
    section_name = serializers.CharField(allow_blank=True)
    shared_department = serializers.BooleanField()
    department = serializers.CharField()
    department_id = serializers.IntegerField()
    cost_center = serializers.CharField()
    cost_center_id = serializers.IntegerField()
    category = serializers.CharField()
    item = serializers.CharField()
    item_code = serializers.CharField()
    unit = serializers.CharField()
    financial_year = serializers.CharField()
    financial_year_id = serializers.IntegerField()
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    unit_cost = serializers.CharField()
    maximum_quantity = serializers.CharField()
    allocated = serializers.CharField()
    spent = serializers.CharField()
    reserved = serializers.CharField()
    available = serializers.CharField()
    quantity_used = serializers.CharField()
    quantity_available = serializers.CharField()
    usage_percent = serializers.CharField()
    remaining = serializers.CharField()
    over_budget = serializers.CharField()
    status = serializers.CharField(help_text="normal, high_usage or out_of_budget")
    spent_3_months = serializers.CharField()
    spent_6_months = serializers.CharField()
    spent_12_months = serializers.CharField()


class BudgetItemPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = BudgetItemRowSerializer(many=True)


class BudgetItemListView(GenericAPIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]
    serializer_class = BudgetItemPageSerializer

    @extend_schema(
        tags=["BUDGETS"],
        summary="List approved item budgets within the viewer's budget authority",
        parameters=[
            OpenApiParameter(name, int)
            for name in ("financial_year", "school", "department", "cost_center", "budget_period", "page")
        ] + [OpenApiParameter("search", str), OpenApiParameter("status", str)],
        responses=BudgetItemPageSerializer,
    )
    def get(self, request):
        items = visible_items(request.user)
        filters = {"financial_year": "line__allocation__financial_year_id",
                   "department": "line__allocation__cost_center__department_id", "cost_center": "line__allocation__cost_center_id"}
        for key, field in filters.items():
            if request.query_params.get(key):
                try:
                    value = int(request.query_params[key])
                except ValueError:
                    raise ValidationError({key: "Choose a valid filter."})
                items = items.filter(**{field: value})
        if request.query_params.get("school"):
            try:
                school_id = int(request.query_params["school"])
            except ValueError:
                raise ValidationError({"school": "Choose a valid filter."})
            items = items.filter(
                Q(school_id=school_id)
                | Q(shared_department=True, line__allocation__cost_center__department__campuses=school_id)
            ).distinct()
        if request.query_params.get("budget_period"):
            try:
                period = FinancialPeriod.objects.get(pk=int(request.query_params["budget_period"]), kind=FinancialPeriod.Kind.BUDGET_PERIOD)
            except (ValueError, FinancialPeriod.DoesNotExist):
                raise ValidationError({"budget_period": "Choose a valid budget period."})
            items = items.filter(start_date__lte=period.end_date, end_date__gte=period.start_date)
        query = request.query_params.get("search", "").strip()[:150]
        if query:
            items = items.filter(Q(catalogue_item__name__icontains=query) | Q(catalogue_item__code__icontains=query)
                | Q(category__name__icontains=query) | Q(school__name__icontains=query) | Q(section__name__icontains=query)
                | Q(line__allocation__cost_center__name__icontains=query)
                | Q(line__allocation__cost_center__department__name__icontains=query))
        status = request.query_params.get("status", "")
        if status:
            if status not in {"normal", "high_usage", "out_of_budget"}:
                raise ValidationError({"status": "Choose a valid status."})
            from requisitions.budget_ledger import usage_totals
            candidates = list(items)
            totals = usage_totals(candidates)
            items = items.filter(pk__in=[item.pk for item in candidates if totals[item.pk]["status"] == status])
        from rest_framework.pagination import PageNumberPagination
        paginator = PageNumberPagination()
        paginator.page_size = 50
        page = paginator.paginate_queryset(items, request)
        from requisitions.budget_ledger import usage_totals
        from requisitions.models import PaymentItemAllocation
        usage = usage_totals(page)
        today = organisation_today()
        spending = {}
        for months in (3, 6, 12):
            month_index = today.year * 12 + today.month - 1 - months
            year, month = divmod(month_index, 12)
            start = today.replace(year=year, month=month + 1, day=min(today.day, monthrange(year, month + 1)[1]))
            spending[months] = {row["reservation__budget_item_id"]: row["total"] for row in PaymentItemAllocation.objects.filter(
                reservation__budget_item_id__in=[item.pk for item in page], payment__payment_date__gte=start,
                payment__payment_date__lte=today).values("reservation__budget_item_id").annotate(total=Sum("amount"))}
        rows = []
        for item in page:
            allocation = item.line.allocation
            center = allocation.cost_center
            rows.append({"id": item.pk, "school": item.school.name, "school_id": item.school_id,
                "section_name": item.section.name if item.section_id else "",
                "shared_department": item.shared_department,
                "department": center.department.name, "department_id": center.department_id,
                "cost_center": center.name, "cost_center_id": center.pk,
                "category": item.category.name, "item": item.catalogue_item.name,
                "item_code": item.catalogue_item.code, "unit": item.unit,
                "financial_year": allocation.financial_year.name, "financial_year_id": allocation.financial_year_id,
                "start_date": item.start_date, "end_date": item.end_date,
                "unit_cost": str(item.unit_cost), "maximum_quantity": str(item.maximum_quantity),
                "allocated": str(item.amount),
                **{key: str(value) if isinstance(value, Decimal) else value for key, value in usage[item.pk].items()},
                "spent_3_months": str(spending[3].get(item.pk, 0)),
                "spent_6_months": str(spending[6].get(item.pk, 0)),
                "spent_12_months": str(spending[12].get(item.pk, 0))})
        record_audit(action="view", module="configuration", request=request, details="Item budgets viewed.")
        return paginator.get_paginated_response(rows)
