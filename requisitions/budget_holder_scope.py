"""Budget Holder request visibility for current item plans and recorded holds."""

from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import TruncDate

from configuration.models import BudgetAllocation, BudgetItem
from configuration.services import ORGANISATION_TIME_ZONE
from departments.models import CostCenter

from .models import ItemBudgetReservation, RequisitionItem


def requests_in_holder_scope(requests, user):
    requests = requests.alias(
        budget_scope_day=TruncDate("submitted_at", tzinfo=ORGANISATION_TIME_ZONE),
    )
    owned = CostCenter.objects.filter(
        department_id=OuterRef("department_id"), department__is_active=True,
        owner=user, is_active=True,
    )
    other_centres = CostCenter.objects.filter(
        department_id=OuterRef("department_id"), is_active=True,
    ).exclude(owner=user)
    allocations = BudgetAllocation.objects.filter(
        cost_center__department_id=OuterRef("department_id"), cost_center__is_active=True,
        financial_year__start_date__lte=OuterRef("budget_scope_day"),
        financial_year__end_date__gte=OuterRef("budget_scope_day"),
    )
    holds = ItemBudgetReservation.objects.filter(
        requisition_id=OuterRef("pk"), submission_at=OuterRef("submitted_at"),
    )
    items = RequisitionItem.objects.filter(requisition_id=OuterRef("pk")).alias(
        submission_day=TruncDate("requisition__submitted_at", tzinfo=ORGANISATION_TIME_ZONE)
    )
    plans = BudgetItem.objects.filter(
        catalogue_item_id=OuterRef("catalogue_item_id"),
        school_id=OuterRef("requisition__school_id"),
        line__allocation__cost_center__department_id=OuterRef("requisition__department_id"),
        start_date__lte=OuterRef("submission_day"), end_date__gte=OuterRef("submission_day"),
    )
    owned_centres = CostCenter.objects.filter(owner=user, is_active=True)
    foreign_holds = holds.exclude(budget_item__line__allocation__cost_center__in=owned_centres)
    foreign_plans = plans.exclude(line__allocation__cost_center__in=owned_centres)
    # Legacy requests use the allocated centres for their submission year, or
    # the active centres when there is no dated allocation to identify them.
    return requests.alias(
        has_owned_centre=Exists(owned),
        has_other_centre=Exists(other_centres),
        has_allocations=Exists(allocations),
        has_foreign_allocation=Exists(allocations.exclude(cost_center__in=owned_centres)),
        has_holds=Exists(holds),
        has_foreign_hold=Exists(foreign_holds),
        has_foreign_plan=Exists(items.filter(Exists(foreign_plans))),
        has_unmapped_item=Exists(items.filter(~Exists(plans))),
        has_items=Exists(items),
    ).filter(has_owned_centre=True).filter(
        Q(has_holds=True, has_foreign_hold=False)
        | (
            Q(has_holds=False, has_foreign_plan=False)
            & (
                Q(has_allocations=True, has_foreign_allocation=False)
                | Q(has_allocations=False, has_other_centre=False)
                | Q(has_items=True, has_unmapped_item=False)
            )
        )
    )
