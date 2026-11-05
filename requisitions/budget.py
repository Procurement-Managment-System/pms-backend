"""Budget figures shared by department and Finance dashboards.

The budgets themselves are not stored here: an administrator configures them
as budget allocations (one per cost centre and financial year, in the
configuration app), so nothing is hard coded and the figures follow any change
made there. This module only adds up what the department's purchase requests
have used of that budget.

How a request counts against its department's budget:

* pending   -- submitted before Finance validation (shown, not deducted)
* reserved  -- Finance-validated requests awaiting later approvals (committed)
* committed -- approved, received, delivered or disputed (money promised)
* spent     -- verified (delivery confirmed, so the money is used)

Available = allocated - committed - spent. Requests are placed in a financial
year by the date they were submitted. The amounts are the estimated costs
entered on the requests (DH-002); purchase orders and payments will replace
them in later stories.

A request only carries a department, not a cost centre or budget line, so the
committed and spent figures are for the whole department. The allocation of
each cost centre is shown alongside them.
"""

from datetime import date
from decimal import Decimal

from django.db.models import Case, CharField, DecimalField, ExpressionWrapper, F, Sum, Value, When
from django.db.models.functions import TruncMonth
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from configuration.models import BudgetAllocation, FinancialYear
from departments.models import Campus, Department

from .models import FinanceBudgetValidation, Requisition, RequisitionItem
from .services import approval_request_total, requisition_total

ZERO = Decimal("0.00")

PENDING_STATUSES = (Requisition.Status.SUBMITTED,)
COMMITTED_STATUSES = (
    Requisition.Status.APPROVED,
    Requisition.Status.RECEIVED,
    Requisition.Status.DELIVERED,
    Requisition.Status.DISPUTED,
)
SPENT_STATUSES = (Requisition.Status.VERIFIED,)


def financial_year_on(day):
    """The financial year that contains ``day``, or None."""
    return (
        FinancialYear.objects.filter(start_date__lte=day, end_date__gte=day)
        .order_by("-start_date")
        .first()
    )


def default_financial_year():
    """The year containing today, else the most recent one, else None."""
    return financial_year_on(date.today()) or FinancialYear.objects.order_by(
        "-start_date"
    ).first()


def available_financial_years():
    return [
        {"id": year.pk, "name": year.name}
        for year in FinancialYear.objects.order_by("-start_date")
    ]


def _year_data(year):
    if year is None:
        return None
    return {
        "id": year.pk,
        "name": year.name,
        "start_date": year.start_date,
        "end_date": year.end_date,
        "is_closed": year.is_closed,
    }


def budget_activity(departments, year=None):
    """Costed request lines, scoped once for both budget dashboards."""
    rows = RequisitionItem.objects.filter(
        requisition__department__in=departments,
        requisition__status__in=PENDING_STATUSES + COMMITTED_STATUSES + SPENT_STATUSES,
        requisition__submitted_at__isnull=False,
        estimated_unit_cost__isnull=False,
    )
    if year is not None:
        rows = rows.filter(
            requisition__submitted_at__date__gte=year.start_date,
            requisition__submitted_at__date__lte=year.end_date,
        )
    return rows.order_by().annotate(
        # Later approvals must not make the same reserved funds available again.
        budget_status=Case(
            When(
                requisition__status=Requisition.Status.SUBMITTED,
                requisition__budget_reserved_amount__isnull=False,
                then=Value(Requisition.Status.APPROVED),
            ),
            default=F("requisition__status"),
            output_field=CharField(),
        ),
        budget_line_total=ExpressionWrapper(
            F("estimated_unit_cost") * F("quantity"),
            output_field=DecimalField(max_digits=18, decimal_places=2),
        )
    )


def status_totals(department, year):
    """Estimated totals of the department's requests in ``year``, by status."""
    rows = budget_activity([department.pk], year).values("budget_status").annotate(
        total=Sum("budget_line_total")
    )
    return {row["budget_status"]: row["total"] or ZERO for row in rows}


def department_budget(department, year):
    """The budget figures of ``department`` for ``year`` (None means no year)."""
    allocations = []
    totals = {}
    if year is not None:
        allocations = list(
            BudgetAllocation.objects.filter(
                cost_center__department=department, financial_year=year
            )
            .select_related("cost_center")
            .prefetch_related("lines")
            .order_by("cost_center__name")
        )
        totals = status_totals(department, year)

    allocated = sum((a.amount for a in allocations), ZERO)
    pending = sum((totals.get(s, ZERO) for s in PENDING_STATUSES), ZERO)
    committed = sum((totals.get(s, ZERO) for s in COMMITTED_STATUSES), ZERO)
    spent = sum((totals.get(s, ZERO) for s in SPENT_STATUSES), ZERO)
    utilization = None
    if allocated > 0:
        utilization = ((committed + spent) / allocated * 100).quantize(
            Decimal("0.01")
        )

    return {
        "department": {"id": department.pk, "name": department.name},
        "financial_year": _year_data(year),
        "has_budget": bool(allocations),
        "allocated": allocated,
        "pending": pending,
        "committed": committed,
        "spent": spent,
        "available": allocated - committed - spent,
        "utilization_percent": utilization,
        "cost_centers": [
            {
                "id": allocation.cost_center_id,
                "code": allocation.cost_center.code,
                "name": allocation.cost_center.name,
                "allocated": allocation.amount,
                "lines": [
                    {
                        "id": line.pk,
                        "code": line.code,
                        "name": line.name,
                        "gl_code": line.gl_code,
                        "amount": line.amount,
                    }
                    for line in allocation.lines.all()
                ],
            }
            for allocation in allocations
        ],
    }


def reserve_budget(requisition):
    """Reserve a department budget inside the locked Finance transaction.

    Locking the department serializes approvals of different requests against
    the same balance. Allocation rows and the financial year are also locked
    so their values cannot change while the reservation is recorded.
    """
    if requisition.department_id is None or requisition.submitted_at is None:
        raise ValidationError({"department_budget": "A submitted request needs a department and submission date."})
    department = Department.objects.select_for_update().get(pk=requisition.department_id)
    if not department.is_active:
        raise ValidationError({"department_budget": "The request's department is inactive."})
    year = financial_year_on(timezone.localdate(requisition.submitted_at))
    if year is None:
        raise ValidationError({"department_budget": "No financial year covers the request's submission date."})
    year = FinancialYear.objects.select_for_update().get(pk=year.pk)
    if year.is_closed:
        raise ValidationError({"department_budget": "The request's financial year is closed."})
    list(BudgetAllocation.objects.select_for_update().filter(
        cost_center__department=department, financial_year=year,
    ).order_by("pk").values_list("pk", flat=True))
    total = approval_request_total(requisition)
    summary = department_budget(department, year)
    if requisition.budget_reserved_amount is not None:
        if requisition.budget_reserved_amount != total:
            raise ValidationError({"department_budget": "The request total no longer matches its budget reservation."})
        if not summary["has_budget"]:
            raise ValidationError({"department_budget": "No budget is allocated to this department for the request's financial year."})
        if summary["available"] < ZERO:
            raise ValidationError({"department_budget": "The department budget is no longer sufficient for this reservation."})
        return {"financial_year": year, "available_amount": summary["available"] + total}
    if not summary["has_budget"]:
        raise ValidationError({"department_budget": "No budget is allocated to this department for the request's financial year."})
    if total > summary["available"]:
        raise ValidationError({"department_budget": "The request total exceeds the available department budget."})
    requisition.budget_reserved_amount = total
    requisition.save(update_fields=["budget_reserved_amount", "updated_at"])
    return {"financial_year": year, "available_amount": summary["available"]}


def validate_finance_budget(requisition, validated_by):
    """Record Finance's current-round check and reserve funds on success."""
    if requisition.submitted_at is None:
        raise ValidationError({"detail": "Only a submitted request can be budget-validated."})

    previous_validation = requisition.finance_budget_validations.filter(
        submission_at=requisition.submitted_at
    ).first()
    was_reserved = requisition.budget_reserved_amount is not None
    total = approval_request_total(requisition)
    year = None
    available = None
    try:
        reservation = reserve_budget(requisition)
    except ValidationError as error:
        year = financial_year_on(timezone.localdate(requisition.submitted_at))
        if requisition.department_id and year is not None:
            available = department_budget(requisition.department, year)["available"]
            if requisition.budget_reserved_amount is not None:
                available += requisition.budget_reserved_amount
        detail = error.detail
        if isinstance(detail, dict):
            messages = []
            for value in detail.values():
                messages.extend(
                    str(item) for item in (value if isinstance(value, (list, tuple)) else [value])
                )
            message = " ".join(messages)
        else:
            message = str(detail)
        is_sufficient = False
    else:
        year = reservation["financial_year"]
        available = reservation["available_amount"]
        message = "Sufficient funds are available for this request."
        is_sufficient = True

    if (
        is_sufficient
        and was_reserved
        and previous_validation is not None
        and previous_validation.is_sufficient
        and previous_validation.requested_amount == total
    ):
        return previous_validation, False

    validation = FinanceBudgetValidation.objects.create(
        requisition=requisition,
        submission_at=requisition.submitted_at,
        financial_year=year,
        validated_by=validated_by,
        requested_amount=total,
        available_amount=available,
        is_sufficient=is_sufficient,
        message=message,
    )
    return validation, True


def request_budget(requisition):
    """What a purchase request means for its department's budget (DH-008 AC 2).

    A request that is still waiting is not part of the committed figure yet,
    so its total is taken off the available balance here. One that is already
    approved (or further on) is counted, so the balance is left as it is.
    """
    department = requisition.department
    if department is None:
        return None

    day = (
        timezone.localdate(requisition.submitted_at)
        if requisition.submitted_at
        else date.today()
    )
    summary = department_budget(department, financial_year_on(day))
    total = requisition_total(requisition)
    already_counted = (
        requisition.status in COMMITTED_STATUSES + SPENT_STATUSES
        or (requisition.status == Requisition.Status.SUBMITTED and requisition.budget_reserved_amount is not None)
    )
    after = summary["available"] if already_counted else summary["available"] - total

    return {
        "financial_year": summary["financial_year"],
        "has_budget": summary["has_budget"],
        "allocated": summary["allocated"],
        "pending": summary["pending"],
        "committed": summary["committed"],
        "spent": summary["spent"],
        "available": summary["available"],
        "request_total": total,
        "available_after_request": after,
        "exceeds_available": summary["has_budget"] and after < 0,
    }

def finance_budget_dashboard(*, year=None, campus=None, department=None):
    """Finance totals use the same status rules as department budgets.

    Empty year means all years. Months follow submission dates, matching the
    existing financial-year attribution; spent means verified estimated value,
    not a payment ledger. Pending requests do not reduce the remaining balance.
    """
    departments = Department.objects.all()
    campuses = list(Campus.objects.order_by("name"))
    campus_ids = {item.name.casefold(): item.pk for item in campuses}
    options = [
        {"id": item.pk, "name": item.name, "campus_id": campus_ids.get(item.campus.casefold())}
        for item in departments
    ]
    if campus is not None:
        departments = departments.filter(campus__iexact=campus.name)
    if department is not None:
        departments = departments.filter(pk=department.pk)
    allocations = BudgetAllocation.objects.filter(cost_center__department__in=departments)
    if year is not None:
        allocations = allocations.filter(financial_year=year)
    allocated = {
        row["cost_center__department_id"]: row["total"]
        for row in allocations.order_by()
        .values("cost_center__department_id")
        .annotate(total=Sum("amount"))
    }
    activity = budget_activity(departments, year)
    totals = {}
    department_totals = activity.values(
        "requisition__department_id", "budget_status"
    ).annotate(total=Sum("budget_line_total"))
    for row in department_totals:
        statuses = totals.setdefault(row["requisition__department_id"], {})
        statuses[row["budget_status"]] = row["total"]
    department_budgets = []
    for item in departments:
        statuses = totals.get(item.pk, {})
        committed = sum((statuses.get(status, ZERO) for status in COMMITTED_STATUSES), ZERO)
        spent = sum((statuses.get(status, ZERO) for status in SPENT_STATUSES), ZERO)
        allocation = allocated.get(item.pk, ZERO)
        department_budgets.append({
            "id": item.pk, "name": item.name, "campus": item.campus,
            "allocated": allocation, "committed": committed, "spent": spent,
            "remaining": allocation - committed - spent,
        })
    monthly = {}
    monthly_totals = (
        activity.annotate(month=TruncMonth("requisition__submitted_at"))
        .values("month", "budget_status")
        .annotate(total=Sum("budget_line_total"))
    )
    for row in monthly_totals:
        key = row["month"].date().replace(day=1)
        figures = monthly.setdefault(key, {"committed": ZERO, "spent": ZERO})
        if row["budget_status"] in COMMITTED_STATUSES:
            figures["committed"] += row["total"]
        elif row["budget_status"] in SPENT_STATUSES:
            figures["spent"] += row["total"]
    # Include empty months in a selected financial year, including non-calendar years.
    if year is not None:
        month = year.start_date.replace(day=1)
        while month <= year.end_date:
            monthly.setdefault(month, {"committed": ZERO, "spent": ZERO})
            month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    today = timezone.localdate()
    return {
        "financial_years": [
            {"id": item.pk, "name": item.name, "is_current": item.start_date <= today <= item.end_date}
            for item in FinancialYear.objects.order_by("-start_date")
        ],
        "campuses": [{"id": item.pk, "name": item.name} for item in campuses],
        "departments": options,
        "summary": {
            key: sum((item[key] for item in department_budgets), ZERO)
            for key in ("allocated", "committed", "spent", "remaining")
        },
        "department_budgets": department_budgets,
        "monthly_spend": [{"month": month.strftime("%b %Y"), **monthly[month]} for month in sorted(monthly)],
        "calculation_basis": (
            "Requisition estimated costs; verified requests count as spent. "
            "Months use submission dates. Requests awaiting budget approval are not deducted."
        ),
    }
