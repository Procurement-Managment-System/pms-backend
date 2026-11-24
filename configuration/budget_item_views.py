"""Read approved item budgets within the viewer's budget authority."""
from django.db.models import Q
from django.db.models import Sum
from configuration.services import organisation_today
from calendar import monthrange
from decimal import Decimal
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import IsActiveUser, IsInternalUser, IsNotStoreManager
from .models import BudgetItem, FinancialPeriod
from audit.services import record_audit


def visible_items(user):
    from requisitions.services import is_budget_holder
    from .budget_documents import CFO, FINANCE, has_role

    items = BudgetItem.objects.select_related(
        "line__allocation__financial_year", "line__allocation__cost_center__department",
        "school", "catalogue_item", "category",
    )
    if user.is_staff or user.is_superuser or has_role(user, FINANCE) or has_role(user, CFO):
        return items
    if is_budget_holder(user):
        return items.filter(
            line__allocation__cost_center__owner=user,
            line__allocation__cost_center__is_active=True,
            line__allocation__cost_center__department__is_active=True,
        )
    if user.groups.filter(name__iregex=r"^department[ _-]head$").exists():
        return items.filter(line__allocation__cost_center__department__head=user)
    raise PermissionDenied("Budget access is required.")


class BudgetItemListView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

    def get(self, request):
        items = visible_items(request.user)
        filters = {"financial_year": "line__allocation__financial_year_id", "school": "school_id",
                   "department": "line__allocation__cost_center__department_id", "cost_center": "line__allocation__cost_center_id"}
        for key, field in filters.items():
            if request.query_params.get(key):
                try:
                    value = int(request.query_params[key])
                except ValueError:
                    raise ValidationError({key: "Choose a valid filter."})
                items = items.filter(**{field: value})
        if request.query_params.get("budget_period"):
            try:
                period = FinancialPeriod.objects.get(pk=int(request.query_params["budget_period"]), kind=FinancialPeriod.Kind.BUDGET_PERIOD)
            except (ValueError, FinancialPeriod.DoesNotExist):
                raise ValidationError({"budget_period": "Choose a valid budget period."})
            items = items.filter(start_date__lte=period.end_date, end_date__gte=period.start_date)
        query = request.query_params.get("search", "").strip()[:150]
        if query:
            items = items.filter(Q(catalogue_item__name__icontains=query) | Q(catalogue_item__code__icontains=query)
                | Q(category__name__icontains=query) | Q(school__name__icontains=query)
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
