"""Awards above the approved amount (UAT 22 Dec, sections 6 and 8).

A supplier may quote above the requester's estimate. The quote is accepted,
and an award built on it is flagged: Finance (the budget holder) must approve
the higher amount before the award is finalized. Once approved, that amount
is the ceiling every later purchase order or contract is checked against.
"""
from decimal import Decimal

from django.db.models import Max

ZERO = Decimal("0.00")


def base_approved_amount(requisition):
    from .services import requisition_total
    return requisition.budget_reserved_amount or requisition_total(requisition)


def revised_amount(requisition):
    """The highest award amount Finance approved for this request, if any."""
    from .models import Award
    return Award.objects.filter(
        requisition=requisition, budget_revision_status=Award.BudgetRevision.APPROVED,
    ).aggregate(amount=Max("budget_revision_amount"))["amount"]


def approved_amount(requisition):
    """The ceiling for orders and contracts: the approval, or a revised award."""
    base = base_approved_amount(requisition)
    revised = revised_amount(requisition)
    return max(base, revised) if revised else base


def award_value(award):
    """What the winning quote costs for this award's request."""
    from .orders import awarded_line_prices
    requisition = award.requisition
    items = list(requisition.items.select_related("catalogue_item"))
    prices = awarded_line_prices(requisition, award.solicitation, award.winning_quote, items)
    if prices:
        return sum((prices[item.pk] * item.quantity for item in items if item.pk in prices), ZERO)
    return award.winning_quote.amount


def flag_if_over_budget(award):
    """Mark an award for Finance's decision when it exceeds the approved amount."""
    from .models import Award
    value = award_value(award)
    if value is None or value <= approved_amount(award.requisition):
        return False
    award.budget_revision_status = Award.BudgetRevision.PENDING
    award.budget_revision_amount = value
    award.save(update_fields=["budget_revision_status", "budget_revision_amount"])
    from notifications.services import notify_users
    from shared_auth.grants import FINANCE_REVIEW_PERMISSION, users_with_permission
    notify_users(
        users_with_permission(FINANCE_REVIEW_PERMISSION).exclude(pk=award.awarded_by_id).distinct(),
        event="approval_request",
        title="Award above the approved amount",
        message=(
            f"{award.reference} for {award.requisition.title} is UGX {value:,.0f}, above the approved "
            f"UGX {approved_amount(award.requisition):,.0f}. Approve the higher amount or reject it."
        ),
        related=award,
    )
    return True
