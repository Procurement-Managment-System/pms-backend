"""Shared budget accounting: allocation minus unpaid holds minus payments.

Requests charge the financial year of submission. Confirmed payments remain
charged to that budget, even when paid later; monthly spend uses payment dates.
Delivery verification never turns an unpaid commitment into expenditure.
"""

from datetime import date
from decimal import Decimal

from django.db.models import Q, Sum
from django.db import transaction
from rest_framework.exceptions import ValidationError

from configuration.models import BudgetAllocation, BudgetItem, FinancialYear
from configuration.services import filter_organisation_dates, organisation_date, organisation_today
from departments.models import Campus, Department

from .models import FinanceBudgetValidation, Requisition
from .services import approval_request_total, requisition_total

ZERO = Decimal("0.00")

PENDING_STATUSES = (Requisition.Status.SUBMITTED,)
COMMITTED_STATUSES = (
    Requisition.Status.APPROVED,
    Requisition.Status.RECEIVED,
    Requisition.Status.DELIVERED,
    Requisition.Status.DISPUTED,
    Requisition.Status.VERIFIED,
)


def financial_year_on(day):
    """The financial year that contains ``day``, or None."""
    return (
        FinancialYear.objects.filter(start_date__lte=day, end_date__gte=day)
        .order_by("-start_date")
        .first()
    )


def default_financial_year():
    """The year containing today, else the most recent one, else None."""
    return financial_year_on(organisation_today()) or FinancialYear.objects.order_by(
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


def _single_school_department(department, school):
    school_ids = set(department.campuses.values_list('pk', flat=True))
    if school_ids:
        return school_ids == {school.pk}
    return department.campus.strip().casefold() == school.name.strip().casefold()


def accounting_rows(departments, year=None, *, school=None, include_legacy=False):
    """Payments are spent; unpaid approved values remain encumbered."""
    requests = Requisition.objects.filter(department__in=departments, submitted_at__isnull=False)
    if school is not None:
        scope = Q(school=school)
        if include_legacy:
            scope |= Q(school__isnull=True)
        requests = requests.filter(scope)
    if year:
        # A just-created model instance may still hold ISO strings for DateFields.
        start = FinancialYear._meta.get_field("start_date").to_python(year.start_date)
        end = FinancialYear._meta.get_field("end_date").to_python(year.end_date)
        requests = filter_organisation_dates(
            requests, "submitted_at", {"date_from": start, "date_to": end},
        )
    for request in requests.prefetch_related("items", "payments"):
        paid = sum((payment.amount for payment in request.payments.all()), ZERO)
        total = request.budget_reserved_amount
        if total is None:
            total = sum(((item.estimated_unit_cost or ZERO) * item.quantity for item in request.items.all()), ZERO)
        held = request.status in COMMITTED_STATUSES or (
            request.status == Requisition.Status.SUBMITTED and request.budget_reserved_amount is not None)
        yield {"request": request, "spent": paid, "committed": max(ZERO, total - paid) if held else ZERO,
               "pending": total if request.status == Requisition.Status.SUBMITTED and not held else ZERO}


def status_totals(department, year, *, school=None, include_legacy=False):
    totals = {"pending": ZERO, "committed": ZERO, "spent": ZERO}
    for row in accounting_rows([department.pk], year, school=school, include_legacy=include_legacy):
        for key in totals:
            totals[key] += row[key]
    return totals


def holder_budget_totals(department, year, allocations, eligible_allocations, *, school, include_legacy):
    from .budget_ledger import matching_budget_items, usage_totals

    allocation_ids = {allocation.pk for allocation in allocations}
    totals = {"pending": ZERO, "committed": ZERO, "spent": ZERO}
    if not eligible_allocations.exclude(pk__in=allocation_ids).exists():
        return status_totals(department, year, school=school, include_legacy=include_legacy)

    item_budgets = BudgetItem.objects.filter(line__allocation_id__in=allocation_ids)
    if school is not None:
        item_budgets = item_budgets.filter(school=school)
    items = list(item_budgets)
    for usage in usage_totals(items).values():
        totals["committed"] += usage["reserved"]
        totals["spent"] += usage["spent"]

    if items:
        for activity in accounting_rows([department.pk], year, school=school, include_legacy=include_legacy):
            if not activity["pending"]:
                continue
            request = activity["request"]
            matches = matching_budget_items(request)
            for row in request.items.all():
                plan = matches.get(row.pk)
                if plan and plan.line.allocation_id in allocation_ids:
                    totals["pending"] += (row.estimated_unit_cost or ZERO) * row.quantity
    return totals


def department_budget(department, year, *, school=None, holder=None):
    """The budget figures of ``department`` for ``year`` (None means no year)."""
    allocations = []
    totals = {}
    if year is not None:
        queryset = BudgetAllocation.objects.filter(
                cost_center__department=department, financial_year=year
            )
        include_legacy = bool(school and _single_school_department(department, school))
        if school is not None:
            scope = Q(cost_center__campus__iexact=school.name)
            if include_legacy:
                scope |= Q(cost_center__campus='')
            queryset = queryset.filter(scope)
        eligible_allocations = queryset
        if holder is not None:
            ownership = Q(cost_center__owner=holder)
            if school is not None and school.owner_id == holder.pk:
                ownership |= Q(cost_center__owner__isnull=True, cost_center__campus__iexact=school.name)
            queryset = queryset.filter(ownership, cost_center__is_active=True)
        allocations = list(
            queryset
            .select_related("cost_center")
            .prefetch_related("lines")
            .order_by("cost_center__name")
        )
        if holder is not None:
            totals = holder_budget_totals(
                department, year, allocations, eligible_allocations,
                school=school, include_legacy=include_legacy,
            )
        else:
            totals = status_totals(department, year, school=school, include_legacy=include_legacy)

    allocated = sum((a.amount for a in allocations), ZERO)
    pending = totals.get("pending", ZERO)
    committed = totals.get("committed", ZERO)
    spent = totals.get("spent", ZERO)
    utilization = None
    if allocated > 0:
        utilization = ((committed + spent) / allocated * 100).quantize(
            Decimal("0.01")
        )

    return {
        "department": {"id": department.pk, "name": department.name} if department else {"id": 0, "name": "Reviewer scope"},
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


def holder_department_schools(department, holder):
    """The department's schools that ``holder`` heads; ``[None]`` when it has no school."""
    linked = list(department.campuses.all())
    if linked:
        return [school for school in linked if school.owner_id == holder.pk]
    named = Campus.objects.filter(name__iexact=department.campus).exclude(name="").first() if department.campus else None
    if named is None:
        return [None]
    return [named] if named.owner_id == holder.pk else []


def holder_item_budget(department, year, holder, schools):
    school_names = [school.name for school in schools if school is not None]
    if year is None or not school_names:
        return None
    allocations = BudgetAllocation.objects.filter(
        Q(cost_center__owner=holder) | Q(cost_center__owner__isnull=True, cost_center__campus__in=school_names),
        Q(cost_center__campus__in=school_names) | Q(cost_center__campus=""),
        cost_center__department=department, cost_center__is_active=True, financial_year=year,
    )
    plans = BudgetItem.objects.filter(line__allocation__in=allocations)
    if not plans.filter(Q(section__isnull=False) | Q(shared_department=True)).exists():
        return None
    # Legacy aggregate allocations still use the original accounting summary.
    plan_totals = {
        entry["line__allocation_id"]: entry["total"]
        for entry in plans.values("line__allocation_id").annotate(total=Sum("amount"))
    }
    if any(plan_totals.get(pk) != amount for pk, amount in allocations.values_list("pk", "amount")):
        return None
    scoped = plans.filter(Q(school__name__in=school_names) | Q(shared_department=True))
    return item_scope_budget(department, year, list(scoped.select_related(
        "section", "line__allocation__cost_center",
    )))


def holder_department_budget(department, year, holder):
    """A Budget Holder's figures for ``department``, counted only in the schools they head."""
    schools = holder_department_schools(department, holder)
    scoped = holder_item_budget(department, year, holder, schools)
    if scoped is not None:
        return scoped
    parts = [
        department_budget(department, year, school=school, holder=holder)
        for school in schools
    ]
    if len(parts) == 1:
        return parts[0]
    result = department_budget(department, None)
    result["financial_year"] = _year_data(year)
    centres = {}
    for part in parts:
        for key in ("pending", "committed", "spent"):
            result[key] += part[key]
        for centre in part["cost_centers"]:
            centres.setdefault(centre["id"], centre)
    result["cost_centers"] = sorted(centres.values(), key=lambda centre: centre["name"])
    result["has_budget"] = bool(centres)
    result["allocated"] = sum((centre["allocated"] for centre in centres.values()), ZERO)
    result["available"] = result["allocated"] - result["committed"] - result["spent"]
    used = result["committed"] + result["spent"]
    result["utilization_percent"] = (
        (used / result["allocated"] * 100).quantize(Decimal("0.01")) if result["allocated"] > 0 else None
    )
    return result


@transaction.atomic
def reserve_budget(requisition, *, holder=None):
    if requisition.fulfilment_group_id:
        from .catalogue_workflow import budget_figures
        from .models import OrganisationBudget, CatalogueApprovalGroup
        group = CatalogueApprovalGroup.objects.get(pk=requisition.fulfilment_group_id)
        if not group.budget_id:
            # Submitted without a school/shop budget: nothing is reserved; the
            # approved lines still bound the value (validate_fulfilment).
            if group.status != 'APPROVED':
                raise ValidationError({'budget': 'This group is no longer approved.'})
            return {'financial_year': financial_year_on(organisation_today()), 'available_amount': None}
        budget = OrganisationBudget.objects.select_for_update().get(pk=group.budget_id)
        if group.status != 'APPROVED' or not budget.approved or budget.financial_year.is_closed:
            raise ValidationError({'budget': 'This group no longer has an approved open budget.'})
        if approval_request_total(requisition) > group.reserved_amount:
            raise ValidationError({'budget': 'Procurement prices exceed the approved group reservation.'})
        return {'financial_year': budget.financial_year, 'available_amount': Decimal(budget_figures(budget)['available'])}
    if requisition.school_id or requisition.shop_id:
        from .models import OrganisationBudget
        from .catalogue_workflow import budget_figures
        from departments.models import School, Shop
        # Serialize old reservations with activation of a new organisation budget.
        target = requisition.shop if requisition.shop_id else requisition.school
        (Shop if requisition.shop_id else School).objects.select_for_update().get(pk=target.pk)
        day = organisation_date(requisition.submitted_at) if requisition.submitted_at else organisation_today()
        pool = OrganisationBudget.objects.select_for_update().filter(
            school_id=None if requisition.shop_id else requisition.school_id,
            shop_id=requisition.shop_id, approved=True, financial_year__is_closed=False,
            financial_year__start_date__lte=day, financial_year__end_date__gte=day).first()
        if pool:
            own = requisition.budget_reserved_amount or ZERO
            if approval_request_total(requisition) > Decimal(budget_figures(pool)['available']) + own:
                raise ValidationError({'budget': 'The school/shop pool cannot cover this reservation alongside catalogue requests.'})
    """Reserve a department budget inside the locked Finance transaction.

    Locking the department serializes approvals of different requests against
    the same balance. Allocation rows and the financial year are also locked
    so their values cannot change while the reservation is recorded.
    """
    if requisition.budget_exception_requested_at:
        raise ValidationError({"department_budget": "This request is awaiting exception review."})
    if requisition.department_id is None or requisition.submitted_at is None:
        raise ValidationError({"department_budget": "A submitted request needs a department and submission date."})
    department = Department.objects.select_for_update().get(pk=requisition.department_id)
    if not department.is_active:
        raise ValidationError({"department_budget": "The request's department is inactive."})
    year = financial_year_on(organisation_date(requisition.submitted_at))
    if year is None:
        raise ValidationError({"department_budget": "No financial year covers the request's submission date."})
    year = FinancialYear.objects.select_for_update().get(pk=year.pk)
    if year.is_closed:
        raise ValidationError({"department_budget": "The request's financial year is closed."})
    list(BudgetAllocation.objects.select_for_update().filter(
        cost_center__department=department, financial_year=year,
    ).order_by("pk").values_list("pk", flat=True))
    total = approval_request_total(requisition)
    summary = requisition_budget_summary(requisition, year, holder=holder)
    if requisition.budget_reserved_amount is not None:
        if requisition.budget_reserved_amount != total:
            raise ValidationError({"department_budget": "The request total no longer matches its budget reservation."})
        if not summary["has_budget"]:
            raise ValidationError({"department_budget": "No budget is allocated to this department and school for the request's financial year."})
        if summary["available"] < ZERO:
            raise ValidationError({"department_budget": "The department budget is no longer sufficient for this reservation."})
        from .budget_ledger import reserve_items
        reserve_items(requisition, year, holder=holder)
        return {"financial_year": year, "available_amount": summary["available"] + total}
    if not summary["has_budget"]:
        raise ValidationError({"department_budget": "No budget is allocated to this department and school for the request's financial year."})
    if total > summary["available"]:
        raise ValidationError({"department_budget": "Out of budget. Request exception review."})
    from .budget_ledger import reserve_items
    reserve_items(requisition, year, holder=holder)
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
        year = financial_year_on(organisation_date(requisition.submitted_at))
        if requisition.department_id and year is not None:
            available = requisition_budget_summary(requisition, year)["available"]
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
        message = (
            "Sufficient funds are available for this request." if available is not None
            else "No school or shop budget applies: this request went ahead without a budget check."
        )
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


def item_scope_budget(department, year, plans):
    from .budget_ledger import usage_totals

    summary = department_budget(department, None)
    summary["financial_year"] = _year_data(year)
    usage = usage_totals(plans)
    centres = {}
    for plan in plans:
        line = plan.line
        centre = line.allocation.cost_center
        row = centres.setdefault(centre.pk, {
            "id": centre.pk, "code": centre.code, "name": centre.name,
            "allocated": ZERO, "lines": [],
        })
        row["allocated"] += plan.amount
        label = plan.section.name if plan.section_id else ""
        row["lines"].append({
            "id": line.pk, "code": line.code, "name": f"{line.name} / {label}" if label else line.name,
            "gl_code": line.gl_code, "amount": plan.amount,
        })
        summary["allocated"] += plan.amount
        summary["committed"] += usage[plan.pk]["reserved"]
        summary["spent"] += usage[plan.pk]["spent"]
    summary["cost_centers"] = list(centres.values())
    summary["has_budget"] = bool(plans)
    summary["available"] = summary["allocated"] - summary["committed"] - summary["spent"]
    if summary["allocated"]:
        summary["utilization_percent"] = (
            (summary["committed"] + summary["spent"]) / summary["allocated"] * 100
        ).quantize(Decimal("0.01"))
    return summary


def requisition_budget_summary(requisition, year, *, holder=None):
    from .services import is_shop_budget_holder

    if requisition.shop_id and holder and is_shop_budget_holder(holder):
        holder = None
    department = requisition.department
    if year and requisition.school_id:
        from .budget_ledger import holder_can_use_plan, matching_budget_items

        school_plans = Q(school_id=requisition.school_id)
        if not requisition.section_id:
            school_plans &= Q(section__isnull=False)
        uses_scoped_funds = BudgetItem.objects.filter(
            Q(shared_department=True) | school_plans,
            line__allocation__financial_year=year,
            line__allocation__cost_center__department=department,
        ).exists()
        if uses_scoped_funds:
            plans = {plan.pk: plan for plan in matching_budget_items(requisition, year=year).values()}
            return item_scope_budget(department, year, [
                plan for plan in plans.values()
                if holder is None or holder_can_use_plan(holder, requisition, plan)
            ])
    return department_budget(department, year, school=requisition.school, holder=holder)


def request_budget(requisition, *, holder=None, approval_level=None):
    """What a purchase request means for its department's budget (DH-008 AC 2).

    A request that is still waiting is not part of the committed figure yet,
    so its total is taken off the available balance here. One that is already
    approved (or further on) is counted, so the balance is left as it is.
    """
    department = requisition.department
    if department is None:
        return None

    day = (
        organisation_date(requisition.submitted_at)
        if requisition.submitted_at
        else organisation_today()
    )
    year = financial_year_on(day)
    summary = requisition_budget_summary(requisition, year, holder=holder)
    total = requisition_total(requisition)
    already_counted = (
        requisition.status in COMMITTED_STATUSES
        or (requisition.status == Requisition.Status.SUBMITTED and requisition.budget_reserved_amount is not None)
    )
    after = summary["available"] if already_counted else summary["available"] - total

    item_issue = ""
    if year and requisition.submitted_at:
        from .budget_ledger import reserve_items
        try:
            reserve_items(requisition, year, persist=False, holder=holder)
        except ValidationError as error:
            item_issue = " ".join(str(message) for messages in error.detail.values() for message in (messages if isinstance(messages, list) else [messages]))
    exceeds = after < 0 or "out of budget" in item_issue.lower()
    approval_limit = approval_level.approval_limit if approval_level else None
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
        "exceeds_available": exceeds,
        "item_budget_issue": item_issue,
        "requires_exception": exceeds or (approval_limit is not None and total > approval_limit),
    }

def finance_budget_dashboard(*, year=None, campus=None, department=None):
    """Finance and department views use identical encumbrance/payment accounting."""
    departments = Department.objects.prefetch_related('campuses')
    campuses = list(Campus.objects.order_by("name"))
    campus_ids = {item.name.casefold(): item.pk for item in campuses}
    options = [
        {"id": item.pk, "name": item.name, "campus_id": campus_ids.get(item.campus.casefold()),
         "campus_ids": [school.pk for school in item.campuses.all()] or ([campus_ids[item.campus.casefold()]] if item.campus.casefold() in campus_ids else [])}
        for item in departments
    ]
    if campus is not None:
        departments = departments.filter(
            Q(campuses=campus) | Q(campuses__isnull=True, campus__iexact=campus.name)
        ).distinct()
    if department is not None:
        departments = departments.filter(pk=department.pk)
    allocations = BudgetAllocation.objects.filter(cost_center__department__in=departments)
    if year is not None:
        allocations = allocations.filter(financial_year=year)
    legacy_department_ids = set()
    ambiguous_scope = False
    if campus is not None:
        legacy_department_ids = {item.pk for item in departments if _single_school_department(item, campus)}
        ambiguous_scope = allocations.filter(cost_center__campus='').exclude(cost_center__department_id__in=legacy_department_ids).exists()
        allocations = allocations.filter(
            Q(cost_center__campus__iexact=campus.name)
            | Q(cost_center__campus='', cost_center__department_id__in=legacy_department_ids)
        )
    allocated = {
        row["cost_center__department_id"]: row["total"]
        for row in allocations.order_by()
        .values("cost_center__department_id")
        .annotate(total=Sum("amount"))
    }
    activity = list(accounting_rows(departments, year))
    if campus is not None:
        activity = [row for row in activity if row['request'].school_id == campus.pk
            or (row['request'].school_id is None and row['request'].department_id in legacy_department_ids)]
    totals = {}
    monthly = {}
    for row in activity:
        request = row["request"]
        figures = totals.setdefault(request.department_id, {"committed": ZERO, "spent": ZERO})
        figures["committed"] += row["committed"]
        figures["spent"] += row["spent"]
        month = organisation_date(request.submitted_at).replace(day=1)
        monthly.setdefault(month, {"committed": ZERO, "spent": ZERO})["committed"] += row["committed"]
        for payment in request.payments.all():
            month = payment.payment_date.replace(day=1)
            monthly.setdefault(month, {"committed": ZERO, "spent": ZERO})["spent"] += payment.amount
    department_budgets = []
    for item in departments:
        statuses = totals.get(item.pk, {})
        committed = statuses.get("committed", ZERO)
        spent = statuses.get("spent", ZERO)
        allocation = allocated.get(item.pk, ZERO)
        department_budgets.append({
            "id": item.pk, "name": item.name, "campus": campus.name if campus is not None else item.campus,
            "allocated": allocation, "committed": committed, "spent": spent,
            "remaining": allocation - committed - spent,
        })
    # Include empty months in a selected financial year, including non-calendar years.
    if year is not None:
        month = year.start_date.replace(day=1)
        while month <= year.end_date:
            monthly.setdefault(month, {"committed": ZERO, "spent": ZERO})
            month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    today = organisation_today()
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
            "Spent: confirmed payments by payment date. Reserved: unpaid approved amounts."
            + (" Some cost centres are not assigned to a school and are excluded from this school filter." if ambiguous_scope else "")
        ),
    }
