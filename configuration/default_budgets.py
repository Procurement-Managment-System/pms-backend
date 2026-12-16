"""Preview-only helpers for starter department budgets.

The feature is intentionally controlled by a setting so the preview can be
turned off without deleting any existing budget data.
"""

from datetime import date
from decimal import Decimal

from django.conf import settings

from configuration.models import BudgetAllocation, BudgetLine, FinancialYear
from departments.models import CostCenter


DEFAULT_AMOUNT = Decimal("1000000.00")
DEFAULT_LINE_NAME = "General procurement budget"


def ensure_default_department_budget(department, *, force=False, amount=None):
    """Ensure a starter allocation exists for *department*.

    Returns ``(allocation, allocation_created, line_created)`` or
    ``(None, False, False)`` when the preview switch is off or the department
    is not active. Existing allocations are
    never changed, so real budget work is preserved when the preview is
    disabled later.
    """
    if not force and not getattr(settings, "DEFAULT_DEPARTMENT_BUDGETS_ENABLED", False):
        return None, False, False
    if not department.is_active or department.activation_pending:
        return None, False, False

    today = date.today()
    year = FinancialYear.objects.filter(
        is_closed=False,
        start_date__lte=today,
        end_date__gte=today,
    ).order_by("-start_date").first()
    if year is None:
        year = FinancialYear.objects.create(
            name=f"Financial year {today.year}",
            start_date=date(today.year, 1, 1),
            end_date=date(today.year, 12, 31),
        )

    code = f"DEFAULT-{department.code}"[:30]
    centre = CostCenter.objects.filter(code=code).first()
    if centre is None:
        centre = CostCenter.objects.create(
            name=f"General budget - {department.name}",
            code=code,
            department=department,
            campus=department.campus,
        )
    elif centre.department_id != department.pk:
        # The department code is unique, so this indicates manually-created
        # data that needs an administrator's attention. Do not reassign it.
        return None, False, False

    allocation_amount = amount if amount is not None else getattr(
        settings, "DEFAULT_DEPARTMENT_BUDGET_AMOUNT", DEFAULT_AMOUNT,
    )
    if allocation_amount <= 0:
        raise ValueError("The default department budget amount must be greater than zero.")
    allocation, created = BudgetAllocation.objects.get_or_create(
        cost_center=centre,
        financial_year=year,
        defaults={"amount": allocation_amount},
    )
    if allocation.amount <= 0 and centre.code.startswith("DEFAULT-"):
        allocation.amount = allocation_amount
        allocation.save(update_fields=["amount", "updated_at"])
    line_created = False
    if allocation.amount > 0 and not allocation.lines.exists():
        BudgetLine.objects.create(
            allocation=allocation,
            name=DEFAULT_LINE_NAME,
            code=f"{centre.code}-GENERAL"[:50],
            gl_code=f"PREVIEW-{department.code}"[:50],
            amount=allocation.amount,
        )
        line_created = True
    return allocation, created, line_created
