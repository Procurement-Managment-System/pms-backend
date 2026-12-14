"""Mirror approved legacy school budgets into the catalogue workflow pool.

Legacy school budgets become cost-centre allocations only after Finance and CFO
approval. Catalogue requests need one school-wide annual pool, so a consistent
approved submission set is mirrored into OrganisationBudget without changing
the underlying allocations.
"""

from decimal import Decimal, InvalidOperation

from django.contrib.auth import get_user_model
from django.db import transaction

from configuration.models import BudgetAllocation, BudgetSubmission
from departments.models import School
from .models import OrganisationBudget


def sync_school_budget(school_id, financial_year_id, *, apply=False):
    """Return a safe mirror plan, optionally creating the annual pool.

    The mirror is created only when approved BudgetSubmission rows reconcile
    exactly to their resulting BudgetAllocation records. Existing pools are
    never overwritten, including pools awaiting approval.
    """
    school = School.objects.select_for_update().get(pk=school_id)
    existing = OrganisationBudget.objects.filter(
        school_id=school_id, shop__isnull=True, financial_year_id=financial_year_id,
    ).first()
    if existing:
        return {"status": "exists_approved" if existing.approved else "exists_pending", "budget_id": existing.pk}

    if BudgetSubmission.objects.filter(
        school_id=school_id, financial_year_id=financial_year_id,
    ).exclude(status__in=("Approved", "Rejected")).exists():
        return {"status": "school_submission_still_pending"}

    submissions = list(BudgetSubmission.objects.filter(
        school_id=school_id, financial_year_id=financial_year_id, status="Approved",
    ).select_related("submitted_by").order_by("pk"))
    if not submissions:
        return {"status": "no_approved_school_submissions"}

    expected = {}
    total = Decimal("0.00")
    for submission in submissions:
        if not isinstance(submission.rows, list) or not submission.rows:
            return {"status": "invalid_submission_rows", "submission_id": submission.pk}
        for row in submission.rows:
            try:
                center_id = int(row["cost_center"])
                amount = Decimal(str(row["amount"]))
            except (KeyError, TypeError, ValueError, InvalidOperation):
                return {"status": "invalid_submission_rows", "submission_id": submission.pk}
            if not amount.is_finite() or amount < 0:
                return {"status": "invalid_submission_rows", "submission_id": submission.pk}
            expected[center_id] = expected.get(center_id, Decimal("0.00")) + amount
            total += amount

    allocations = dict(BudgetAllocation.objects.filter(
        financial_year_id=financial_year_id,
        cost_center_id__in=expected,
    ).values_list("cost_center_id", "amount"))
    if allocations != expected:
        return {"status": "allocations_do_not_match_approved_submissions"}

    final_submission = submissions[-1]
    approver_id = next((entry.get("user_id") for entry in reversed(final_submission.decisions or [])
                        if entry.get("stage") == "Pending CFO" and entry.get("decision") == "approve"), None)
    approver = get_user_model().objects.filter(pk=approver_id).first() if approver_id else None
    if not approver:
        return {"status": "final_cfo_approval_actor_missing"}

    result = {
        "status": "ready",
        "school": school.name,
        "financial_year_id": financial_year_id,
        "amount": total,
        "submission_count": len(submissions),
    }
    if apply:
        budget = OrganisationBudget.objects.create(
            school=school,
            financial_year_id=financial_year_id,
            amount=total,
            approved=True,
            created_by=submissions[0].submitted_by,
            approved_by=approver,
        )
        result.update(status="created", budget_id=budget.pk)
    return result


@transaction.atomic
def sync_approved_school_budget(school_id, financial_year_id):
    """Create a mirror after the legacy school budget reaches final approval."""
    return sync_school_budget(school_id, financial_year_id, apply=True)
