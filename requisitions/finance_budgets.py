"""P6: Finance cost-centre budget figures for a budget financial year.

Rules (all amounts UGX, computed in the database):

- allocated: the cost centre's ``BudgetAllocation`` amounts for the year.
- spent: confirmed payments attributed, through ``PaymentItemAllocation``, to
  item reservations under the cost centre's allocation for the year.
- committed: unreleased item reservations under that allocation whose
  purchase request is approved or later (approved, received, delivered,
  disputed or verified, the same statuses the department budget treats as
  committed), minus the confirmed payments already attributed to those
  reservations, never below zero.
- available: allocated minus committed minus spent (can be negative).
"""

from decimal import Decimal

from django.db.models import DecimalField, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from configuration.models import BudgetAllocation, FinancialYear
from configuration.services import organisation_today
from core.permissions import CanAccessFinance
from departments.models import CostCenter

from .budget import COMMITTED_STATUSES
from .models import ItemBudgetReservation, PaymentItemAllocation, RequisitionPayment

MONEY = DecimalField(max_digits=18, decimal_places=2)
ZERO = Value(Decimal("0.00"), output_field=MONEY)


class FinanceBudgetYearSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    start = serializers.DateField(source="start_date")
    end = serializers.DateField(source="end_date")
    is_current = serializers.BooleanField()


class CostCentreBudgetSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    code = serializers.CharField()
    name = serializers.CharField()
    department = serializers.IntegerField(source="department_id")
    department_name = serializers.CharField(source="department.name")
    allocated = serializers.DecimalField(max_digits=18, decimal_places=2)
    committed = serializers.DecimalField(max_digits=18, decimal_places=2)
    spent = serializers.DecimalField(max_digits=18, decimal_places=2)
    available = serializers.DecimalField(max_digits=18, decimal_places=2)


def _total(queryset, field):
    """A correlated SUM that yields zero when there are no rows."""
    return Coalesce(
        Subquery(queryset.order_by().values(group=Value(1)).annotate(total=Sum(field)).values("total")[:1],
                 output_field=MONEY),
        ZERO,
        output_field=MONEY,
    )


def cost_centre_budgets(year):
    under_centre = {
        "line__allocation__cost_center": OuterRef("pk"),
        "line__allocation__financial_year": year,
    }
    reservation_scope = {f"reservation__budget_item__{key}": value for key, value in under_centre.items()}
    confirmed = {"payment__status": RequisitionPayment.Status.CONFIRMED}
    allocated = _total(BudgetAllocation.objects.filter(cost_center=OuterRef("pk"), financial_year=year), "amount")
    spent = _total(PaymentItemAllocation.objects.filter(**reservation_scope, **confirmed), "amount")
    held = _total(ItemBudgetReservation.objects.filter(
        **{f"budget_item__{key}": value for key, value in under_centre.items()},
        released_at__isnull=True, requisition__status__in=COMMITTED_STATUSES,
    ), "amount")
    paid_on_held = _total(PaymentItemAllocation.objects.filter(
        **reservation_scope, **confirmed,
        reservation__released_at__isnull=True, reservation__requisition__status__in=COMMITTED_STATUSES,
    ), "amount")
    return (
        CostCenter.objects.filter(is_active=True, activation_pending=False)
        .select_related("department")
        .annotate(allocated=allocated, spent=spent)
        .annotate(committed=Greatest(held - paid_on_held, ZERO, output_field=MONEY))
        .annotate(available=F("allocated") - F("committed") - F("spent"))
        .order_by("department__name", "code")
    )


class BudgetFinancialYearListView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessFinance]
    serializer_class = FinanceBudgetYearSerializer
    pagination_class = None

    @extend_schema(
        tags=["FINANCE"],
        summary="List budget financial years",
        operation_id="finance_budget_financial_years",
        responses={200: FinanceBudgetYearSerializer(many=True)},
    )
    def get(self, request):
        today = organisation_today()
        years = list(FinancialYear.objects.order_by("-start_date"))
        for year in years:
            year.is_current = year.start_date <= today <= year.end_date
        return Response(self.get_serializer(years, many=True).data)


class CostCentreBudgetListView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessFinance]
    serializer_class = CostCentreBudgetSerializer
    pagination_class = None

    @extend_schema(
        tags=["FINANCE"],
        summary="List cost-centre budget figures for a financial year",
        description=__doc__,
        operation_id="finance_cost_centre_budgets",
        parameters=[OpenApiParameter("financial_year", int, required=True, description="Budget financial year id.")],
        responses={200: CostCentreBudgetSerializer(many=True), 400: OpenApiTypes.OBJECT, 404: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        raw = request.query_params.get("financial_year", "").strip()
        if not raw:
            raise ValidationError({"financial_year": "The financial_year parameter is required."})
        if not raw.isdigit():
            raise ValidationError({"financial_year": "The financial_year parameter must be a number."})
        year = get_object_or_404(FinancialYear, pk=int(raw))
        return Response(self.get_serializer(cost_centre_budgets(year), many=True).data)
