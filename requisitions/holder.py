"""Who holds a request now, and what they must do next (UAT 22 Dec, section 2).

The UAT asked for the actual assignee's name and role ("Finance – Martha"),
the status and the next action at every stage, from review to payment.
``current_holder`` answers that for catalogue requests and their fulfilment
requests. The action history is the request's work activity.
"""
from django.utils import timezone

MAX_NAMES = 5


def _name(user):
    return user.get_full_name().strip() or user.get_username()


def _people(users, role):
    users = list(users[:MAX_NAMES + 1]) if hasattr(users, "__getitem__") else list(users)
    people = [{"id": user.pk, "name": _name(user), "role": role} for user in users[:MAX_NAMES]]
    return people, len(users) > MAX_NAMES


def _holder(stage, role, users, next_action, *, claimed_by=None):
    if claimed_by is not None:
        people, more = [{"id": claimed_by.pk, "name": _name(claimed_by), "role": role}], False
    else:
        people, more = _people(users, role)
    label = f"{role} – {', '.join(person['name'] for person in people)}" if people else f"{role} – no one assigned yet"
    return {"stage": stage, "role": role, "people": people, "more_people": more,
            "claimed": claimed_by is not None, "label": label, "next_action": next_action}


def _staff(*permissions):
    from shared_auth.grants import users_with_permission
    return users_with_permission(*permissions).filter(is_active=True).distinct().order_by("first_name", "username")


def current_holder(req):
    """The stage, the people holding it, and the next action; None when finished."""
    if req.routing_mode != "catalogue" and not req.catalogue_parent_id:
        return None
    if req.status == "DRAFT":
        return _holder("Draft", "Requester", [req.requester], "Complete and submit the request.")
    if req.status == "REJECTED":
        return None
    if req.catalogue_parent_id or req.fulfilment_group_id:
        return _fulfilment_holder(req)
    return _approval_holder(req)


def _approval_holder(req):
    from . import catalogue_workflow as workflow
    from .catalogue_workflow_api import higher_candidates
    from .models import CatalogueReviewTask

    groups = list(req.approval_groups.select_related("claimed_by").order_by("pk"))
    if any(group.status == "RETURNED" for group in groups):
        return _holder("Returned", "Requester", [req.requester], "Correct the returned items and resubmit them.")
    task = CatalogueReviewTask.objects.filter(group__requisition=req, status__in=["OPEN", "CLAIMED"]).select_related(
        "claimed_by", "group__requisition", "reviewer_category").order_by("pk").first()
    if task:
        role = f"Reviewer ({task.reviewer_category.name})" if task.reviewer_category_id else "Reviewer"
        return _holder("Review", role, workflow.eligible_reviewers(task).order_by("first_name", "username"),
            "Claim the review and check the specifications.", claimed_by=task.claimed_by if task.status == "CLAIMED" else None)
    group = next((group for group in groups if group.status == "PENDING"), None)
    if group:
        label = workflow.CLASS_LABELS.get(group.procurement_class, "")
        role = f"Approver ({label})" if label else "Approver"
        return _holder("Approval", role, workflow.group_approvers(group).order_by("first_name", "username"),
            "Claim the approval and approve, return or reject the items.", claimed_by=group.claimed_by)
    escalation = req.catalogue_escalations.filter(revision=req.catalogue_revision, status="PENDING").select_related(
        "level").order_by("level__order", "pk").first()
    if escalation:
        role = escalation.level.role or escalation.level.name
        action = ("Check the budget and approve the request for Procurement."
                  if "finance" in role.casefold() else f"Give the {escalation.level.name} approval.")
        candidates = higher_candidates(escalation.level).exclude(pk=req.requester_id).order_by("first_name", "username")
        return _holder(escalation.level.name, role, candidates, action)
    if req.status == "COMPLETED":
        children = list(req.fulfilment_requests.all())
        holders = [current_holder(child) for child in children]
        holders = [holder for holder in holders if holder]
        return holders[0] if holders else None
    return None


def _fulfilment_holder(req):
    from shared_auth.grants import (CFO_PERMISSION, FINANCE_PERMISSION, FINANCE_REVIEW_PERMISSION,
                                    PROCUREMENT_OFFICER_PERMISSION, STORE_PERMISSION)
    from .models import Award, Solicitation
    from .orders import purchase_order_solicitation

    procurement = _staff(PROCUREMENT_OFFICER_PERMISSION)
    order = req.purchase_order if hasattr(req, "purchase_order") else None
    contract = req.service_contract if hasattr(req, "service_contract") else None
    if req.payment_status == "PAID":
        return None
    if order:
        if order.signing_state == "PENDING_CFO":
            return _holder("Purchase order", "CFO", _staff(CFO_PERMISSION), "Sign the purchase order.")
        if order.signing_state == "UNSIGNED":
            return _holder("Purchase order", "Procurement Officer", procurement, "Send the purchase order for signature.")
        if not order.dispatched_at:
            return _holder("Purchase order", "Procurement Officer", procurement, "Dispatch the signed purchase order to the supplier.")
        if order.receiving_status != "RECEIVED":
            return _holder("Delivery", "Store Manager", _staff(STORE_PERMISSION),
                "Receive the delivery and record the goods received note."
                if order.receiving_status == "NOT_RECEIVED" else "Receive the rest of the partial delivery.")
        return _holder("Payment", "Finance", _staff(FINANCE_PERMISSION, FINANCE_REVIEW_PERMISSION),
            "Verify the invoice and record the payment.")
    if contract:
        if contract.status in ("DRAFT", "RETURNED"):
            return _holder("Contract", "Procurement Officer", procurement, "Complete the contract and send it for approval.")
        if contract.status == "PENDING":
            return _holder("Contract", "Contract approver", _staff(CFO_PERMISSION), "Approve the contract.")
        if contract.status == "APPROVED":
            return _holder("Payment", "Finance", _staff(FINANCE_PERMISSION, FINANCE_REVIEW_PERMISSION),
                "Verify the invoice and record the payment.")
        return None
    solicitation = purchase_order_solicitation(req)
    if solicitation is None:
        if hasattr(req, "single_source_purchase"):
            return _holder("Ordering", "Procurement Officer", procurement, "Create the purchase order or contract.")
        return _holder("Sourcing", "Procurement Officer", procurement,
            "Choose direct procurement, an RFQ or a restricted tender, and create the sourcing record.")
    if solicitation.status == Solicitation.Status.DRAFT:
        return _holder("Sourcing", "Procurement Officer", procurement, "Publish the RFQ or tender to suppliers.")
    if solicitation.closing_at and solicitation.closing_at > timezone.now():
        return _holder("Quotations", "Suppliers", [], f"Suppliers quote until {timezone.localtime(solicitation.closing_at):%d %b %Y %H:%M}.")
    award = Award.objects.filter(requisition=req, solicitation=solicitation).order_by("-pk").first()
    if award is None:
        return _holder("Evaluation", "Evaluation committee / Procurement", procurement,
            "Score the quotations and recommend an award.")
    if award.status == Award.Status.DRAFT:
        if award.budget_revision_status == Award.BudgetRevision.PENDING:
            return _holder("Award", "Finance", _staff(FINANCE_REVIEW_PERMISSION), "Approve or reject the higher award amount.")
        if award.budget_revision_status == Award.BudgetRevision.REJECTED:
            return _holder("Award", "Procurement Officer", procurement,
                "Finance rejected the higher amount: revise the request or choose another quotation.")
        return _holder("Award", "Procurement Officer / CFO", procurement, "Confirm and finalize the award.")
    return _holder("Ordering", "Procurement Officer", procurement, "Create the purchase order or contract.")
