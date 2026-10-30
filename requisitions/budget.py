"""Department budget figures for a Department Head (DH-008).

The budgets themselves are not stored here: an administrator configures them
as budget allocations (one per cost centre and financial year, in the
configuration app), so nothing is hard coded and the figures follow any change
made there. This module only adds up what the department's purchase requests
have used of that budget.

How a request counts against its department's budget:

* pending   -- submitted and waiting for approval (shown, not deducted)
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

from django.db.models import DecimalField, ExpressionWrapper, F, Sum
from django.utils import timezone

from configuration.models import BudgetAllocation, FinancialYear

from .models import Requisition, RequisitionItem
from .services import requisition_total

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


def status_totals(department, year):
    """Estimated totals of the department's requests in ``year``, by status."""
    line_total = ExpressionWrapper(
        F("estimated_unit_cost") * F("quantity"),
        output_field=DecimalField(max_digits=18, decimal_places=2),
    )
    rows = (
        RequisitionItem.objects.filter(
            requisition__department=department,
            requisition__status__in=PENDING_STATUSES
            + COMMITTED_STATUSES
            + SPENT_STATUSES,
            requisition__submitted_at__date__gte=year.start_date,
            requisition__submitted_at__date__lte=year.end_date,
            estimated_unit_cost__isnull=False,
        )
        .order_by()
        .values("requisition__status")
        .annotate(total=Sum(line_total))
    )
    return {row["requisition__status"]: row["total"] or ZERO for row in rows}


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
    already_counted = requisition.status in COMMITTED_STATUSES + SPENT_STATUSES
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