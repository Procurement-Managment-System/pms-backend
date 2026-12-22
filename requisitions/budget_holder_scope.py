"""Budget Holder request visibility: the holder's schools first, then budget lines.

A Budget Holder is the head of a school (``School.owner``). A request belongs
to its ``school``; when that is blank, to its department's only school. A
request whose department has several schools and no recorded school belongs
to no Budget Holder. Departments linked to no school at all (legacy data)
keep cost-centre scope alone.
"""

from django.contrib.auth import get_user_model
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce, TruncDate

from configuration.models import BudgetAllocation, BudgetItem
from configuration.services import ORGANISATION_TIME_ZONE
from departments.models import CostCenter, Department, School
from shared_auth.grants import reviewed_shop_ids

from .models import ItemBudgetReservation, RequisitionItem

SchoolLink = Department.campuses.through


def requests_in_holder_schools(requests, user):
    """Requests whose school is one the user heads."""
    links = SchoolLink.objects.filter(department_id=OuterRef("department_id"))
    named = School.objects.filter(name__iexact=OuterRef("department__campus")).exclude(name="")
    return requests.alias(
        dept_has_school=Exists(links),
        dept_owned_school=Exists(links.filter(school__owner=user)),
        dept_foreign_school=Exists(links.exclude(school__owner=user)),
        dept_named_school=Exists(named),
        dept_named_owned=Exists(named.filter(owner=user)),
    ).filter(
        Q(school__owner=user)
        | Q(school__isnull=True, dept_has_school=True, dept_owned_school=True, dept_foreign_school=False)
        | Q(school__isnull=True, dept_has_school=False, dept_named_owned=True)
        | Q(school__isnull=True, dept_has_school=False, dept_named_school=False)
    )


def departments_in_holder_schools(departments, user):
    """Departments of a school the user heads, or linked to no school at all."""
    links = SchoolLink.objects.filter(department_id=OuterRef("pk"))
    named = School.objects.filter(name__iexact=OuterRef("campus")).exclude(name="")
    return departments.alias(
        has_school=Exists(links), owned_school=Exists(links.filter(school__owner=user)),
        named_school=Exists(named), named_owned=Exists(named.filter(owner=user)),
    ).filter(
        Q(owned_school=True)
        | Q(has_school=False, named_owned=True)
        | Q(has_school=False, named_school=False)
    )


def requests_in_holder_scope(requests, user):
    from .services import is_shop_budget_holder

    ordinary = requests.filter(shop__isnull=True)
    scoped = school_requests_in_holder_scope(ordinary, user)
    if is_shop_budget_holder(user):
        return requests.filter(Q(shop__isnull=False) | Q(pk__in=scoped.values("pk")))
    return scoped


def school_requests_in_holder_scope(requests, user):
    links = SchoolLink.objects.filter(department_id=OuterRef("department_id"))
    requests = requests_in_holder_schools(requests, user).alias(
        budget_scope_day=TruncDate("submitted_at", tzinfo=ORGANISATION_TIME_ZONE),
        scope_school_name=Coalesce(
            F("school__name"), Subquery(links.values("school__name")[:1]), F("department__campus"),
        ),
    )
    # Only centres of the request's own school (or unlabelled ones) compete for it.
    same_school = Q(campus="") | Q(campus__iexact=OuterRef("scope_school_name"))
    owned = CostCenter.objects.filter(
        department_id=OuterRef("department_id"), department__is_active=True,
        owner=user, is_active=True,
    )
    other_centres = CostCenter.objects.filter(
        same_school, department_id=OuterRef("department_id"), is_active=True,
    ).exclude(owner=user)
    unassigned_school_centres = other_centres.filter(
        owner__isnull=True, campus__iexact=OuterRef("scope_school_name"),
    ).exclude(campus="")
    outside_school_centres = other_centres.exclude(
        owner__isnull=True, campus__iexact=OuterRef("scope_school_name"),
    )
    allocations = BudgetAllocation.objects.filter(
        Q(cost_center__campus="") | Q(cost_center__campus__iexact=OuterRef("scope_school_name")),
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
        has_unassigned_school_centre=Exists(unassigned_school_centres),
        has_outside_school_centre=Exists(outside_school_centres),
        has_allocations=Exists(allocations),
        has_foreign_allocation=Exists(allocations.exclude(cost_center__in=owned_centres)),
        has_holds=Exists(holds),
        has_foreign_hold=Exists(foreign_holds),
        has_foreign_plan=Exists(items.filter(Exists(foreign_plans))),
        has_unmapped_item=Exists(items.filter(~Exists(plans))),
        has_items=Exists(items),
    ).filter(
        Q(school__owner=user, school__is_active=True, school__activation_pending=False,
          has_unassigned_school_centre=True, has_outside_school_centre=False)
        | (Q(has_owned_centre=True) & (
            Q(has_holds=True, has_foreign_hold=False)
            | (Q(has_holds=False, has_foreign_plan=False) & (
                Q(has_allocations=True, has_foreign_allocation=False)
                | Q(has_allocations=False, has_other_centre=False)
                | Q(has_items=True, has_unmapped_item=False)
            ))
        ))
    )


def limited_to_holder_scope(request, view=None):
    """A Budget Holder without Finance or Procurement access opens only their scope."""
    from core.permissions import CanAccessProcurement, acts_as_admin

    from .services import is_budget_holder, is_finance_user

    user = request.user
    return bool(
        is_budget_holder(user) and not acts_as_admin(user)
        and not is_finance_user(user)
        and not CanAccessProcurement().has_permission(request, view)
    )


def holder_visible_requests(requests, user):
    """Own requests, headed departments and the holder's school scope.

    Filters by primary key so callers can still lock rows with select_for_update.
    """
    scoped = requests_in_holder_scope(requests, user)
    visible = requests.filter(
        Q(requester=user) | Q(department__head=user, shop__isnull=True) | Q(shop_id__in=reviewed_shop_ids(user))
        | Q(pk__in=scoped.values("pk"))
        | Q(pk__in=covered_request_ids(requests, user))
    )
    return requests.filter(pk__in=visible.values("pk"))


def covered_request_ids(requests, user):
    """Pending requests the user may decide now as an active delegate of their school's head."""
    from approvals.models import Delegation
    from configuration.services import organisation_today

    from .models import Requisition
    from .services import approval_level_for_user, is_budget_holder

    today = organisation_today()
    principals = [
        principal for principal in get_user_model().objects.filter(
            pk__in=Delegation.objects.filter(
                delegate=user, is_active=True, start_date__lte=today, end_date__gte=today,
            ).values("delegator_id"),
            is_active=True,
        ) if is_budget_holder(principal)
    ]
    pending = requests.filter(status=Requisition.Status.SUBMITTED).select_related(None).prefetch_related(None)
    ids = set()
    for principal in principals:
        for requisition in requests_in_holder_scope(pending, principal):
            if requisition.pk not in ids and approval_level_for_user(user, requisition) is not None:
                ids.add(requisition.pk)
    return list(ids)
