"""Budget overview across a holder's active departments."""

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from configuration.models import FinancialYear
from core.permissions import IsBudgetHolder

from .budget import ZERO, available_financial_years, default_financial_year, holder_department_budget
from .serializers import BudgetDepartmentSerializer, BudgetFinancialYearSerializer, BudgetYearOptionSerializer
from .services import budget_holder_departments


class BudgetHolderTotalsSerializer(serializers.Serializer):
    allocated = serializers.DecimalField(max_digits=18, decimal_places=2)
    pending = serializers.DecimalField(max_digits=18, decimal_places=2)
    committed = serializers.DecimalField(max_digits=18, decimal_places=2)
    spent = serializers.DecimalField(max_digits=18, decimal_places=2)
    available = serializers.DecimalField(max_digits=18, decimal_places=2)


class BudgetHolderDepartmentTotalsSerializer(BudgetHolderTotalsSerializer):
    department = BudgetDepartmentSerializer()
    has_budget = serializers.BooleanField()


class BudgetHolderOverviewSerializer(BudgetHolderTotalsSerializer):
    financial_year = BudgetFinancialYearSerializer(allow_null=True)
    available_years = BudgetYearOptionSerializer(many=True)
    currency = serializers.CharField()
    departments = BudgetHolderDepartmentTotalsSerializer(many=True)


class BudgetHolderOverviewView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsBudgetHolder]
    serializer_class = BudgetHolderOverviewSerializer

    @extend_schema(
        tags=["BUDGET HOLDER"],
        summary="View budget totals across my assigned departments",
        parameters=[OpenApiParameter("financial_year", int, description="Financial year ID. Defaults to the current year.")],
        responses=BudgetHolderOverviewSerializer,
    )
    def get(self, request):
        raw_year = request.query_params.get("financial_year", "").strip()
        if raw_year and not raw_year.isdecimal():
            raise ValidationError({"financial_year": "The financial year must be a number."})
        year = get_object_or_404(FinancialYear, pk=int(raw_year)) if raw_year else default_financial_year()
        departments = [
            holder_department_budget(department, year, request.user)
            for department in budget_holder_departments(request.user).order_by("name", "pk")
        ]
        totals = {
            key: sum((department[key] for department in departments), ZERO)
            for key in ("allocated", "pending", "committed", "spent", "available")
        }
        return Response(self.get_serializer({
            **totals,
            "financial_year": year,
            "available_years": available_financial_years(),
            "currency": "UGX",
            "departments": departments,
        }).data)
