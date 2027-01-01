"""Routing and notification helpers for requisitions.

Configured route stages determine the current and next approval levels.
Requests without a configured route retain the legacy global level chain.
Emergency requests use the expedited route and its configured role holders.
"""

import hashlib
import json
import re
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as ModelValidationError
from django.db import IntegrityError, transaction
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from django.db.models import Q
from django.utils import timezone

from approvals.models import ApprovalLevel, ApprovalRule
from configuration.models import WorkflowRoute
from departments.models import CostCenter, Department
from core.permissions import CanAccessFinance, CanAccessProcurement, acts_as_admin
from shared_auth import authorization
from shared_auth.grants import (
    APPROVE_PERMISSION, BOARD_INVITED_PERMISSION, BOARD_PERMISSION, BUDGET_HOLDER_PERMISSION, CFO_PERMISSION,
    FINANCE_REVIEW_PERMISSION, SHOP_BUDGET_PERMISSION, has_any_pms_permission, has_pms_permission,
    acts_for_role, non_approver_ids, step_role_approvers, users_with_permission,
)
from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from notifications.models import Notification, NotificationEvent
from notifications.services import approval_deadline, notify_staff, notify_user, notify_users, resolve_approval_notifications

from .models import Requisition, RequisitionPayment, RequisitionReview, SingleSourcePurchase, SpecificationDelegation

User = get_user_model()


@transaction.atomic
def record_single_source_purchase(*, requisition, supplier, justification, request):
    """Record sourcing without repeating or bypassing requisition approval."""
    from suppliers.models import Supplier

    if not CanAccessProcurement().has_permission(request, None):
        raise PermissionDenied("Procurement access is required.")
    requisition = Requisition.objects.select_for_update().get(pk=requisition.pk)
    if requisition.requester_id == request.user.pk:
        raise PermissionDenied("You cannot process your own procurement request.")
    if requisition.status != Requisition.Status.APPROVED:
        raise ValidationError({"requisition": "Only approved requests can be processed."})
    if requisition.items.filter(quotation_file_line__isnull=False).exists():
        raise ValidationError({"requisition": "This request has prepared RFQ items. Remove the RFQ file before starting another sourcing document."})
    if SingleSourcePurchase.objects.filter(requisition=requisition).exists():
        raise ValidationError({"requisition": "A single-source purchase is already recorded."})
    if requisition.solicitations.exists() or requisition.sourcing_document_links.exists():
        raise ValidationError({"requisition": "Competitive sourcing is already recorded for this request."})
    if hasattr(requisition, "purchase_order"):
        raise ValidationError({"requisition": "A Purchase Order already exists for this request."})
    supplier = Supplier.objects.select_for_update().get(pk=supplier.pk)
    if supplier.status != Supplier.Status.ACTIVE:
        raise ValidationError({"supplier": "Select an active supplier."})
    justification = justification.strip()
    if not justification:
        raise ValidationError({"justification": "A single-source justification is required."})
    purchase = SingleSourcePurchase.objects.create(
        requisition=requisition, supplier=supplier, justification=justification,
        recorded_by=request.user,
    )
    record_audit(
        action=AuditLog.Action.CREATE, module="requisitions", request=request,
        instance=purchase, details="Single-source purchase recorded for an approved requisition.",
        changes=diff({}, snapshot(purchase)),
    )
    notify_user(
        requisition.requester, title="Single-source purchase recorded",
        message=f"Your request '{requisition.title}' will be sourced from {supplier.name}.",
        related=requisition, deduplication_key=f"single-source:{purchase.pk}",
    )
    return purchase


# --------------------------------------------------------------------------
# Draft workflow (DH-003: a Department Head's own requests)
# --------------------------------------------------------------------------
def is_editable(requisition):
    """Only drafts and returned requests can be changed; submitted ones are locked.

    A requisition that was returned for revision (DH-006) goes back to the
    requester, so it is editable again until it is resubmitted.
    """

    return requisition.status in (
        Requisition.Status.DRAFT,
        Requisition.Status.RETURNED_FOR_REVISION,
    )


def submittable_errors(requisition):
    """Return a mapping of the problems blocking submission.

    An empty mapping means the draft holds enough data to be submitted.
    """

    errors = {}

    # A draft can be saved without a department; approval routing starts from
    # the department, so it must be set before the request is submitted.
    if requisition.department_id is None:
        errors["department"] = ["Choose a department before submitting."]

    if not (requisition.request_type or "").strip():
        errors["request_type"] = ["Choose a request type before submitting."]

    if not requisition.items.exists():
        errors["items"] = ["Add at least one item before submitting."]

    # A draft can sit for days; an item may have been retired meanwhile.
    from catalogue.services import published_items
    if requisition.items.filter(catalogue_item__isnull=False).exclude(catalogue_item__in=published_items()).exists():
        errors["detail"] = "Remove inactive or unpublished catalogue items before submitting."
    else:
        from catalogue.availability import items_for, request_pairs
        allowed = items_for(published_items(), request_pairs(requisition.department, requisition.school))
        if requisition.items.filter(catalogue_item__isnull=False).exclude(catalogue_item__in=allowed).exists():
            errors['items'] = ['Remove items unavailable for your school and department.']

    if requisition.is_emergency and not requisition.emergency_justification.strip():
        errors["emergency_justification"] = [
            "A justification is required for an emergency request."
        ]

    if pending_specification_delegation(requisition) is not None:
        errors["detail"] = (
            "Technical specifications are pending. The request cannot be "
            "submitted until the delegate returns it."
        )

    if requisition.request_type and "items" not in errors:
        message = requisition_item_type_error(
            requisition.request_type,
            [(item.item_type, item.catalogue_item) for item in requisition.items.select_related("catalogue_item")],
        )
        if message:
            errors["items"] = [message]

    return errors


def requisition_item_type_error(request_type, items):
    """Validate line classification consistently on draft writes and submission."""
    if not request_type:
        return None
    mixed = request_type == Requisition.RequestType.MIXED
    types = set()
    for explicit_type, catalogue_item in items:
        line_type = explicit_type or (catalogue_item.type if mixed and catalogue_item else request_type)
        if line_type not in (Requisition.RequestType.GOODS, Requisition.RequestType.SERVICES):
            return "Choose Goods or Services for every line."
        if not mixed and line_type != request_type:
            return f"All lines must match the {request_type} request type."
        if catalogue_item and catalogue_item.type != line_type:
            return f"'{catalogue_item.name}' is not a {line_type} item."
        types.add(line_type)
    if mixed and types != {Requisition.RequestType.GOODS, Requisition.RequestType.SERVICES}:
        return "A mixed request needs at least one goods line and one services line."
    return None


def notify_draft_saved(requisition):
    """Tell the requester that one of their drafts was saved."""

    return notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Draft saved",
        message=f"Your draft '{requisition.title}' was saved.",
        related=requisition,
    )


def notify_draft_updated(requisition):
    """Tell the requester that one of their drafts was updated."""

    return notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Draft updated",
        message=f"Your draft '{requisition.title}' was updated.",
        related=requisition,
    )


# --------------------------------------------------------------------------
# Approval level chain (who signs off)
# --------------------------------------------------------------------------
def get_first_level(requisition=None):
    """The route's first level, or the legacy first active global level."""
    if requisition is not None and requisition.workflow_route_id:
        stages = _approval_stages(requisition)
        return stages[0].approval_level
    return ApprovalLevel.objects.filter(is_active=True).order_by("order").first()


def _approval_stages(requisition):
    """Validate the configured chain before advancing a request through it."""
    from core.read_cache import remember

    return list(remember(
        ("approval-stages", requisition.workflow_route_id),
        lambda: _load_approval_stages(requisition),
    ))


def _load_approval_stages(requisition):
    route = requisition.workflow_route
    stages = list(
        route.stages.select_related("approval_level").order_by("order", "pk")
    )
    levels = [stage.approval_level_id for stage in stages]
    if (
        not route.is_active or not stages or None in levels
        or len(set(levels)) != len(levels)
        or any(not stage.approval_level.is_active for stage in stages)
    ):
        raise ValidationError({
            "workflow_route": (
                "Configure an active route with distinct active approval levels."
            ),
        })
    parallel = [stage for stage in stages if stage.is_parallel]
    if parallel and (
        route.is_exception_path
        or len(parallel) != 2
        or stages.index(parallel[1]) != stages.index(parallel[0]) + 1
        or sum(is_budget_holder_level(stage.approval_level) for stage in parallel) != 1
        or sum(is_finance_level(stage.approval_level) for stage in parallel) != 1
        or not all(stage.is_required for stage in parallel)
    ):
        raise ValidationError({
            "workflow_route": "Parallel review requires adjacent, required Finance and Budget Holder stages on a non-exception route."
        })
    return stages


def current_approval_levels(requisition):
    """The current step, including both branches of a configured parallel pair."""
    if requisition.current_level is None:
        return []
    if not requisition.workflow_route_id:
        return [requisition.current_level]
    stages = _approval_stages(requisition)
    for stage in stages:
        if stage.approval_level_id == requisition.current_level_id:
            if stage.is_parallel:
                return [item.approval_level for item in stages if item.is_parallel]
            return [stage.approval_level]
    raise ValidationError({"workflow_route": "The current approval level is not part of this request's route."})


def current_round_reviews(requisition):
    reviews = requisition.reviews.all()
    return reviews.filter(created_at__gte=requisition.submitted_at) if requisition.submitted_at else reviews.none()


def pending_approval_levels(requisition):
    if requisition.status != Requisition.Status.SUBMITTED:
        return []
    from core.read_cache import remember

    decided = remember(
        ("decided-levels", requisition.pk, requisition.submitted_at),
        lambda: frozenset(current_round_reviews(requisition).values_list("level_id", flat=True)),
    )
    return [level for level in current_approval_levels(requisition) if level.pk not in decided]


# The role names an approval step may carry for the Budget Holder stage.
BUDGET_HOLDER_ROLE_PATTERN = r"^(?:budget[ _-]holder|approver)$"
#: The permissions that make someone a Budget Holder.
BUDGET_HOLDER_PERMISSIONS = (APPROVE_PERMISSION, BUDGET_HOLDER_PERMISSION)


def is_budget_holder_role(role):
    return bool(role and role.lower().replace("_", " ").replace("-", " ").strip() in {"budget holder", "approver"})


def is_budget_holder_level(level):
    return bool(level and is_budget_holder_role(level.role))


def is_department_head_level(level):
    return bool(level and level.role.strip().lower().replace('_', ' ').replace('-', ' ') in {'department head', 'head of department', 'reviewer', 'reviewers', 'head of section', 'shop reviewer'})


def department_head_budget_block(budget):
    """Why a Department Head cannot pass a request on, or None.

    Being over budget does not stop the Department Head: the request goes on
    to the Budget Holder, who decides whether to ask for a budget exception.
    """
    if not budget or not budget['has_budget'] or not budget['financial_year']:
        return 'department_budget', 'No department budget is available for this school and financial year.'
    if budget['financial_year']['is_closed']:
        return 'department_budget', 'The request financial year is closed.'
    issue = budget['item_budget_issue']
    if issue and 'out of budget' not in issue.lower():
        return 'item_budget', issue
    return None


def is_finance_level(level):
    return bool(
        level
        and level.role.strip().lower()
        in {"finance", "finance officer", "cfo", "chief financial officer"}
    )


def is_finance_user(user):
    """Whether ``user`` does Finance approval work (a Finance officer or the CFO)."""
    return bool(user and user.is_authenticated and user.is_active
                and has_any_pms_permission(user, FINANCE_REVIEW_PERMISSION, CFO_PERMISSION))


def finance_users():
    return users_with_permission(FINANCE_REVIEW_PERMISSION, CFO_PERMISSION)


def finance_budget_validated(requisition):
    """Whether Finance approved the budget check for this submission round."""
    if requisition.submitted_at is None:
        return False
    validation = requisition.finance_budget_validations.filter(
        submission_at=requisition.submitted_at
    ).first()
    return bool(
        validation
        and validation.is_sufficient
        and requisition.budget_reserved_amount == validation.requested_amount
    )


#: The local role that holds the shops' budget (it gives ``SHOP_BUDGET_PERMISSION``).
SHOP_BUDGET_HOLDER_ROLE = authorization.SHOP_BUDGET_HOLDER


def is_shop_budget_holder(user):
    return bool(user and user.is_authenticated and user.is_active
                and has_pms_permission(user, SHOP_BUDGET_PERMISSION))


def shop_budget_holders():
    return users_with_permission(SHOP_BUDGET_PERMISSION)


def budget_holder_users():
    return users_with_permission(*BUDGET_HOLDER_PERMISSIONS)


def is_budget_holder(user):
    return bool(
        user and user.is_authenticated and user.is_active
        and (has_any_pms_permission(user, *BUDGET_HOLDER_PERMISSIONS)
             or user.owned_campuses.filter(is_active=True, activation_pending=False).exists()
             or is_shop_budget_holder(user))
    )


def budget_holder_departments(user):
    """Departments of the holder's schools where they own an active cost centre."""
    if not is_budget_holder(user):
        return Department.objects.none()
    from .budget_holder_scope import departments_in_holder_schools

    return departments_in_holder_schools(Department.objects.filter(
        Q(cost_centers__is_active=True, cost_centers__owner=user)
        | Q(campuses__owner=user, campuses__is_active=True, campuses__activation_pending=False)
        | Q(campus__in=user.owned_campuses.filter(is_active=True, activation_pending=False).values("name")),
        is_active=True,
    ), user).distinct()


def excluded_approver_ids(level, requisition):
    """Requesters cannot decide; exception authorizers cannot sign the budget stage."""
    excluded = [requisition.requester_id]
    if is_budget_holder_level(level) and requisition.exception_authorized_by_id:
        excluded.append(requisition.exception_authorized_by_id)
    levels = current_approval_levels(requisition)
    if len(levels) > 1:
        excluded.extend(current_round_reviews(requisition).filter(
            level_id__in=[item.pk for item in levels],
        ).exclude(level=level).values_list("reviewer_id", flat=True))
    return excluded


def can_approve_requisition(user, requisition):
    """The same current-stage permission for API decisions and status displays."""
    return approval_level_for_user(user, requisition) is not None


def has_budget_holder_duty_conflict(user, requisition, level):
    """Keep Budget Holder approval independent across levels and submissions."""
    prior_decisions = requisition.reviews.filter(reviewer=user).exclude(level=level)
    if not (is_budget_holder_level(level) or is_budget_holder(user)):
        return prior_decisions.filter(level__role__iregex=BUDGET_HOLDER_ROLE_PATTERN).exists()
    if prior_decisions.exists():
        return True
    if not is_finance_level(level) and requisition.finance_budget_validations.filter(validated_by=user).exists():
        return True
    returns = AuditLog.objects.filter(
        action=AuditLog.Action.RETURN, module="requisitions", actor=user,
        object_type="requisitions.Requisition", object_id=str(requisition.pk),
    ).values_list("changes", flat=True)
    for changes in returns:
        stage_id = changes.get("decision_level", {}).get("to", changes.get("current_level", {}).get("from"))
        if stage_id is not None and stage_id != level.pk:
            return True
    return False


APPROVAL_BLOCKED_REQUESTER = "You submitted this request, so you cannot approve it (segregation of duties)."
APPROVAL_BLOCKED_OTHER_STAGE = (
    "You already acted on this request at another approval stage, "
    "so you cannot approve it (segregation of duties)."
)
APPROVAL_BLOCKED_NOT_AT_STAGE = "This request is not at your approval stage."


def approval_access(user, requisition):
    """Resolve the caller's approval branch, or a plain-English reason they have none.

    Returns ``(level, reason)``. ``reason`` is None when the caller may decide
    at ``level``, subject to the amount check in ``approval_limit_reason``.
    The approve endpoint and the review screen both use this.
    """
    if user is not None and user.pk == requisition.requester_id:
        return None, APPROVAL_BLOCKED_REQUESTER
    level = approval_level_for_user(user, requisition)
    if level is None:
        if (
            user is not None and requisition.status == Requisition.Status.SUBMITTED
            and requisition.current_level_id is not None
            and any(user.pk in excluded_approver_ids(pending, requisition)
                    for pending in pending_approval_levels(requisition))
        ):
            return None, APPROVAL_BLOCKED_OTHER_STAGE
        return None, APPROVAL_BLOCKED_NOT_AT_STAGE
    if has_budget_holder_duty_conflict(user, requisition, level):
        return level, APPROVAL_BLOCKED_OTHER_STAGE
    return level, None


def approval_limit_reason(level, total):
    """Plain-English reason when ``total`` is above ``level``'s approval limit."""
    limit = level.approval_limit if level is not None else None
    if limit is None or total is None or total <= limit:
        return None
    return f"The request total of UGX {total:,.2f} is above your approval limit of UGX {limit:,.2f}."


def approval_level_for_user(user, requisition):
    if requisition.routing_mode == 'catalogue':
        return None
    """Resolve the caller's pending branch using the established role routing."""
    if (
        user is None or not user.is_active or not user.is_authenticated
        or user.pk == requisition.requester_id
        or requisition.status != Requisition.Status.SUBMITTED
        or requisition.current_level is None or not requisition.current_level.is_active
    ):
        return None
    if not exception_authorization_valid(requisition):
        return None
    levels = pending_approval_levels(requisition)
    # Finance work-queue decisions target Finance even for dual-role accounts.
    if acts_as_admin(user) or is_finance_user(user):
        levels.sort(key=lambda level: not is_finance_level(level))
    for level in levels:
        if user.pk in excluded_approver_ids(level, requisition):
            continue
        approvers = get_approvers(level, requisition)
        if is_budget_holder_level(level) and is_budget_holder(user):
            # School scope is checked on the principal, so active delegates qualify too.
            eligible = user in approvers
        else:
            eligible = user in approvers if approvers else bool(not requisition.workflow_route_id and acts_as_admin(user))
        if eligible:
            return level
    return None


def assigned_reviewer_queue(requests, user):
    from shared_auth.grants import reviewed_shop_ids
    scope = Q(shop_id__in=reviewed_shop_ids(user))
    from departments.reviewers import reviewer_scopes
    for assignment in reviewer_scopes(user):
        match = Q(department__is_active=True, department__activation_pending=False)
        if assignment.school_id:
            match &= Q(school_id=assignment.school_id)
        if assignment.department_id:
            match &= Q(department_id=assignment.department_id)
        scope |= match
    candidates = requests.filter(
        scope, status=Requisition.Status.SUBMITTED, department__isnull=False,
    ).exclude(requester=user).select_related("department__head", "school", "section", "current_level")
    eligible = [
        item.pk for item in candidates
        if is_department_head_level(approval_level_for_user(user, item))
    ]
    return requests.filter(pk__in=eligible)


def get_approvers(level, requisition):
    if level is None or not level.is_active:
        return []
    from approvals.routing import covered_reviewers, request_school
    from approvals.routing import escalation_recipients
    rule, escalated = escalation_recipients(requisition, level)
    if rule and rule.transfer_approval and escalated and not (
        requisition.shop_id and (is_budget_holder_level(level) or is_department_head_level(level))
    ):
        return escalated
    principals = base_approvers(level, requisition)
    if is_budget_holder_level(level):
        # Only the heads of the request's school; their delegates then cover for them.
        principals = budget_holders_for_request(principals, requisition)
    return covered_reviewers(
        principals, school=request_school(requisition),
        excluded=excluded_approver_ids(level, requisition),
    )


def budget_holders_for_request(users, requisition):
    """Keep non-holders; keep Budget Holders only when the request is in their school scope."""
    from .budget_holder_scope import requests_in_holder_scope

    requests = Requisition.objects.filter(pk=requisition.pk)
    return [
        user for user in users
        if not is_budget_holder(user) or requests_in_holder_scope(requests, user).exists()
    ]


def base_approvers(level, requisition):
    """Users who should be asked to approve this requisition at this level.

    Budget Holder stages use active role holders assigned through the
    department's cost centres. Other first stages retain department-head
    routing; later stages use their configured role. Requesters are excluded.
    """
    if level is None or not level.is_active:
        return []
    from evaluations.board_access import is_board_level
    if is_board_level(level):
        members = users_with_permission(BOARD_PERMISSION).exclude(
            pk__in=users_with_permission(BOARD_INVITED_PERMISSION).values("pk"),
        ).exclude(pk__in=non_approver_ids()).exclude(email="").filter(Q(board_member__isnull=True) | Q(board_member__is_active=True))
        if members.exists():
            return list(members.exclude(pk__in=excluded_approver_ids(level, requisition)).distinct())
    if requisition.shop_id and is_budget_holder_level(level):
        return list(shop_budget_holders()
                    .exclude(pk__in=excluded_approver_ids(level, requisition)).distinct())
    first_level = get_first_level(requisition)
    if is_budget_holder_level(level) and (
        requisition.workflow_route_id
        or (requisition.school_id and requisition.school.owner_id)
        or CostCenter.objects.filter(
            department_id=requisition.department_id, is_active=True, owner__isnull=False,
        ).exists()
    ):
        # Unconfigured legacy departments retain the established head fallback.
        return list(User.objects.filter(
            Q(pk__in=budget_holder_users().values("pk"), owned_cost_centers__department_id=requisition.department_id,
              owned_cost_centers__is_active=True, owned_cost_centers__department__is_active=True)
            | Q(owned_campuses=requisition.school_id, owned_campuses__is_active=True,
                owned_campuses__activation_pending=False),
            is_active=True,
        ).exclude(pk__in=excluded_approver_ids(level, requisition)).distinct())
    if first_level is None:
        return []
    if is_department_head_level(level):
        from departments.reviewers import organisational_reviewers
        return organisational_reviewers(requisition)
    if requisition.workflow_route_id or is_finance_level(level) or level.pk != first_level.pk or (
        requisition.workflow_route_id and requisition.workflow_route.is_emergency_path
    ):
        # The step names a role; its approvers hold that role's duty permission.
        role = level.role.strip().lower()
        if requisition.workflow_route_id and role in {'finance', 'finance officer'}:
            approvers = users_with_permission(FINANCE_REVIEW_PERMISSION)
        elif requisition.workflow_route_id and role in {'cfo', 'chief financial officer'}:
            approvers = users_with_permission(CFO_PERMISSION)
        elif is_finance_level(level):
            approvers = finance_users()
        else:
            approvers = step_role_approvers(level.role)
        return list(approvers.exclude(
            pk__in=excluded_approver_ids(level, requisition),
        ).distinct())
    from departments.reviewers import organisational_reviewers
    return organisational_reviewers(requisition)


def alert_approvers(level, requisition, *, overdue=False):
    """Ask the approvers of ``level`` to review ``requisition``.

    Falls back to the administrators when no approver is available for the
    level (nobody is left holding the requisition).
    """
    if level is None:
        return

    if re.search(r"board|committee", level.role or "", re.IGNORECASE):
        from evaluations.board_services import notify_board_attention
        notify_board_attention(requisition, level)

    label = "Emergency requisition" if requisition.is_emergency else "Requisition"
    department_name = requisition.department.name if requisition.department_id else "the requesting school"
    if is_budget_holder_level(level):
        title = "Approver action required"
        message = (
            f"{label} '{requisition.title}' from {department_name} "
            "requires your school's approval. Review the request "
            "and approve, reject, or return it."
        )
    else:
        title = "Approval request"
        message = (
            f"{label} '{requisition.title}' from "
            f"{department_name} is waiting for approval."
        )
    if overdue:
        title = "Approval overdue"
        message = f"'{requisition.title}' from {department_name} is overdue for '{level.name}'."
    elif requisition.is_emergency:
        title = f"EMERGENCY requisition: {requisition.title}"
    event = NotificationEvent.APPROVAL_OVERDUE if overdue else NotificationEvent.APPROVAL_REQUEST
    workflow = {
        "approval_level": level,
        "submission_at": requisition.submitted_at,
        "due_at": approval_deadline(requisition, level),
        "deduplication_key": f"{event}:{requisition.pk}:{requisition.submitted_at}:{requisition.workflow_route_id}:{level.pk}",
    }
    approvers = get_approvers(level, requisition)
    if approvers:
        notify_users(
            approvers,
            event=event,
            title=title,
            message=message,
            related=requisition,
            **workflow,
        )
    else:
        # No available approver: route to an administrator instead.
        notify_staff(
            event=event,
            title=f"{title} (no approver available)",
            message=message,
            related=requisition,
            exclude_user=requisition.requester,
            exclude_user_ids=excluded_approver_ids(level, requisition),
            **workflow,
        )


def route_requisition(requisition):
    """Move a requisition to the first approval level and alert people."""
    level = get_first_level(requisition)
    requisition.status = Requisition.Status.SUBMITTED
    requisition.current_level = level
    # The return reason belongs to the previous round: once the requester has
    # corrected the request and resubmitted it, the round starts clean (DH-006).
    requisition.return_reason = ""
    requisition.returned_at = None
    requisition.exception_authorized_by = None
    requisition.exception_authorized_at = None
    requisition.exception_reason = ""
    requisition.exception_authorized_amount = None
    requisition.exception_fingerprint = ""
    requisition.budget_exception_requested_at = None
    requisition.budget_exception_reason = ""
    requisition.save(
        update_fields=[
            "status",
            "current_level",
            "return_reason",
            "returned_at",
            "exception_authorized_by", "exception_authorized_at", "exception_reason",
            "exception_authorized_amount", "exception_fingerprint",
            "budget_exception_requested_at", "budget_exception_reason",
            "updated_at",
        ]
    )

    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition submitted",
        message=(
            f"Your requisition '{requisition.title}' was submitted successfully."
        ),
        related=requisition,
    )

    for pending in pending_approval_levels(requisition):
        alert_approvers(pending, requisition)
    return level


# --------------------------------------------------------------------------
# Approval decisions (approve / reject / receive)
# --------------------------------------------------------------------------
def next_level(current, requisition=None):
    """The active approval level after ``current``, or None when it is the last.

    ``None`` input means no level is waiting on the requisition, which counts
    as finished.
    """
    if current is None:
        return None
    if requisition is not None and requisition.workflow_route_id:
        stages = _approval_stages(requisition)
        for index, stage in enumerate(stages):
            if stage.approval_level_id == current.pk:
                if stage.is_parallel:
                    index = max(i for i, item in enumerate(stages) if item.is_parallel)
                return stages[index + 1].approval_level if index + 1 < len(stages) else None
        raise ValidationError({"workflow_route": "The current approval level is not part of this request's route."})
    # A Board decision is terminal when an explicit route is not attached.
    # Otherwise newly seeded default levels (Reviewer, Approver, Finance, ...)
    # can be mistaken for subsequent stages of a standalone Board ballot.
    from evaluations.board_access import is_board_level
    if is_board_level(current):
        return None
    return (
        ApprovalLevel.objects.filter(is_active=True, order__gt=current.order)
        .order_by("order")
        .first()
    )


# States of a stage in the approval workflow (DH-009).
STAGE_COMPLETED = "completed"
STAGE_CURRENT = "current"
STAGE_REJECTED = "rejected"
STAGE_UPCOMING = "upcoming"
STAGE_NOT_REQUIRED = "not_required"  # the workflow finished before this stage
STAGE_NOT_REACHED = "not_reached"  # the request was rejected before this stage

_APPROVED_STATUSES = (
    Requisition.Status.APPROVED,
    Requisition.Status.RECEIVED,
    Requisition.Status.DELIVERED,
    Requisition.Status.VERIFIED,
    Requisition.Status.DISPUTED,
)


def approval_stages(requisition):
    """Every stage of the approval workflow with where the request stands (DH-009).

    Only the decisions of the current round count: a request that was returned
    for revision and submitted again starts over from the first stage, though
    its earlier decisions stay in the history. A stage is completed, the
    current one, rejected, upcoming, not required (an approval limit finished
    the workflow before it) or not reached (the request was rejected first).
    """
    if requisition.routing_mode == "catalogue":
        from .catalogue_workflow import approval_stages as catalogue_stages
        return catalogue_stages(requisition)
    if requisition.submitted_at is not None:
        reviews = [
            review
            for review in requisition.reviews.select_related("reviewer")
            if review.created_at >= requisition.submitted_at
        ]
    else:
        reviews = []
    decided = {review.level_id: review for review in reviews if review.level_id}

    levels = ApprovalLevel.objects.filter(
        Q(is_active=True) | Q(pk__in=list(decided))
    ).order_by("order", "name")

    route_stages = {}
    if requisition.workflow_route_id:
        route_stages = {stage.approval_level_id: stage for stage in _approval_stages(requisition)}
        levels = [stage.approval_level for stage in route_stages.values()]
    pending_ids = {level.pk for level in pending_approval_levels(requisition)}
    stages = []
    for level in levels:
        review = decided.get(level.pk)
        if review and review.decision == RequisitionReview.Decision.APPROVED:
            state = STAGE_COMPLETED
        elif review and review.decision == RequisitionReview.Decision.REJECTED:
            state = STAGE_REJECTED
        elif (
            requisition.status == Requisition.Status.SUBMITTED
            and level.pk in pending_ids
        ):
            state = STAGE_CURRENT
        elif requisition.status in _APPROVED_STATUSES:
            state = STAGE_NOT_REQUIRED
        elif requisition.status == Requisition.Status.REJECTED:
            state = STAGE_NOT_REACHED
        else:
            state = STAGE_UPCOMING

        reviewer = review.reviewer if review else None
        route_stage = route_stages.get(level.pk)
        stages.append(
            {
                "id": level.pk,
                "name": level.name,
                "order": route_stage.order if route_stage else level.order,
                "is_parallel": bool(route_stage and route_stage.is_parallel),
                "role": level.role,
                "state": state,
                "approver": (
                    reviewer.get_full_name().strip() or reviewer.get_username()
                    if reviewer
                    else None
                ),
                "approver_id": reviewer.pk if reviewer else None,
                "acted_at": review.created_at if review else None,
                "comment": review.comment if review else "",
            }
        )
    return stages


def requisition_total(requisition):
    """The estimated total of a requisition (items without a cost count as 0)."""
    total = Decimal("0")
    for item in requisition.items.all():
        if item.estimated_unit_cost is not None:
            total += item.estimated_unit_cost * item.quantity
    return total


def within_approval_limit(level, requisition):
    """Whether ``level`` can give the final approval to ``requisition`` (DH-005).

    The limits are not hard coded: administrators configure them as approval
    rules (the approval matrix). An active rule for ``level`` with no
    procurement method covers a value band: the level can finish the workflow
    on its own when the request's estimated total falls inside that band
    (``min_amount`` up to ``max_amount``, or with no upper bound when
    ``max_amount`` is empty). A level with no matching rule never finishes
    early, so the chain continues exactly as before.
    """
    if level is None:
        return False
    total = requisition_total(requisition)
    rules = ApprovalRule.objects.filter(
        level=level,
        is_active=True,
        procurement_method="",
        min_amount__lte=total,
    )
    return any(
        rule.max_amount is None or total <= rule.max_amount for rule in rules
    )


# Independent exception routing; procurement keeps the existing decision gates.

def approval_request_total(requisition):
    """Use the same complete, positive cost requirement for approval and exceptions."""
    items = list(requisition.items.all())
    if not items:
        raise ValidationError({"items": "Add at least one item before approval."})
    unpriced = [
        item.display_name for item in items
        if item.quantity <= 0 or item.estimated_unit_cost is None or item.estimated_unit_cost <= 0
    ]
    if unpriced:
        raise ValidationError({"items": "A positive quantity and estimated cost are required for: " + ", ".join(unpriced)})
    return sum((item.quantity * item.estimated_unit_cost for item in items), Decimal('0.00'))


def exception_request_fingerprint(requisition):
    """Bind independent authorization to the submitted contents and configured route."""
    route = requisition.workflow_route
    stages = _approval_stages(requisition)
    request_values = snapshot(requisition)
    payload = {
        'request': {key: request_values[key] for key in (
            'requester', 'department', 'title', 'request_type', 'is_emergency',
            'emergency_justification', 'technical_specifications', 'submitted_at', 'workflow_route',
        )},
        'items': [snapshot(item) for item in sorted(requisition.items.all(), key=lambda item: item.pk)],
        'route': {
            'type': route.requisition_type, 'active': route.is_active,
            'emergency': route.is_emergency_path, 'exception': route.is_exception_path,
        },
        'stages': [{
            'order': stage.order, 'level': stage.approval_level_id,
            'parallel': stage.is_parallel, 'required': stage.is_required,
            'role': stage.approval_level.role,
            'limit': str(stage.approval_level.approval_limit),
        } for stage in stages],
    }
    if requisition.justification:
        payload["request"]["justification"] = requisition.justification
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def exception_authorization_valid(requisition):
    """Ordinary requests need no exception; exceptional ones must match their grant."""
    route = requisition.workflow_route
    has_authorization = requisition.exception_authorized_by_id is not None
    if not has_authorization and not (route and route.is_exception_path):
        return True
    if not (
        route and route.is_exception_path and not route.is_emergency_path
        and has_authorization and requisition.exception_authorized_at
        and requisition.exception_reason.strip() and requisition.submitted_at
        and requisition.exception_authorized_at >= requisition.submitted_at
        and requisition.exception_authorized_by_id != requisition.requester_id
        and route.requisition_type in ('any', requisition.request_type)
    ):
        return False
    try:
        return (
            requisition.exception_authorized_amount == approval_request_total(requisition)
            and requisition.exception_fingerprint == exception_request_fingerprint(requisition)
        )
    except ValidationError:
        return False


@transaction.atomic
def authorize_exception_route(requisition, *, route_id, reason, request):
    """Authorize routing independently; procurement still uses every normal decision gate.

    The caller holds the requisition row lock. Finance/admin authorization is
    distinct from Budget Holder approval and cannot raise the available budget.
    """
    if not CanAccessFinance().has_permission(request, None):
        raise PermissionDenied('Finance access is required to authorize an exception route.')
    if requisition.requester_id == request.user.pk:
        raise PermissionDenied('You cannot authorize an exception for your own request.')
    if (
        requisition.workflow_route_id == route_id and requisition.exception_reason == reason
        and requisition.exception_authorized_by_id and exception_authorization_valid(requisition)
    ):
        return requisition, False
    if requisition.status != Requisition.Status.SUBMITTED or requisition.submitted_at is None:
        raise ValidationError({'detail': 'Only a submitted request can be routed through an exception.'})
    restarting = bool(requisition.budget_exception_requested_at)
    if not restarting and (requisition.budget_reserved_amount is not None or requisition.reviews.filter(created_at__gte=requisition.submitted_at).exists()):
        raise ValidationError({'detail': 'Return and resubmit the request before changing a route that already has decisions.'})
    route = WorkflowRoute.objects.select_for_update().filter(pk=route_id).first()
    if route is None:
        raise NotFound('Exception route not found.')
    if not route.is_exception_path or route.is_emergency_path:
        raise ValidationError({'workflow_route': 'Select a designated exception route.'})
    if route.requisition_type not in ('any', requisition.request_type):
        raise ValidationError({'workflow_route': 'The exception route does not match this purchase type.'})
    before = snapshot(requisition)
    requisition.workflow_route = route
    stages = _approval_stages(requisition)
    first_level = stages[0].approval_level
    if not is_budget_holder_level(first_level):
        raise ValidationError({'workflow_route': 'The exception route must start with Budget Holder review.'})
    approvers = get_approvers(first_level, requisition)
    if not approvers:
        raise ValidationError({'workflow_route': 'Assign an active Budget Holder to this department before authorizing an exception.'})
    if budget_holder_departments(request.user).filter(pk=requisition.department_id).exists():
        raise PermissionDenied('Exception authorization and Budget Holder approval require independent users.')
    from .budget_ledger import apply_budget_prices
    apply_budget_prices(requisition, request=request)
    total = approval_request_total(requisition)
    from evaluations.board_access import is_board_level, requires_board_value
    if requires_board_value(total) and not any(
        stage.is_required and is_board_level(stage.approval_level) for stage in stages
    ):
        raise ValidationError({"workflow_route": "This request requires an exception route with a required Board approval stage."})
    try:
        Requisition._meta.get_field("exception_authorized_amount").run_validators(total)
    except ModelValidationError as error:
        raise ValidationError({"items": error.messages})
    if restarting:
        from .budget_ledger import release_items
        release_items(requisition)
        requisition.submitted_at = timezone.now()
        requisition.budget_reserved_amount = None
        requisition.budget_exception_requested_at = None
    fingerprint = exception_request_fingerprint(requisition)
    requisition.current_level = first_level
    requisition.exception_authorized_by = request.user
    requisition.exception_authorized_at = timezone.now()
    requisition.exception_reason = reason
    requisition.exception_authorized_amount = total
    requisition.exception_fingerprint = fingerprint
    requisition.save(update_fields=[
        'workflow_route', 'current_level', 'exception_authorized_by', 'exception_authorized_at',
        'exception_reason', 'exception_authorized_amount', 'exception_fingerprint', 'updated_at',
        'submitted_at', 'budget_reserved_amount', 'budget_exception_requested_at',
    ])
    resolve_approval_notifications(requisition, reset=before["workflow_route"] != requisition.workflow_route_id)
    record_audit(
        action=AuditLog.Action.OTHER, module='requisitions', request=request, instance=requisition,
        details=f'Exception route authorized. Reason: {reason}',
        changes=diff(before, snapshot(requisition)),
    )
    alert_approvers(first_level, requisition)
    notify_user(
        requisition.requester, event=NotificationEvent.GENERAL,
        title='Exception route authorized',
        message=f"Your requisition '{requisition.title}' was routed to Budget Holder exception review. Reason: {reason}",
        related=requisition,
    )
    return requisition, True


def approve_requisition(requisition, deciding_level=None, *, reviewer=None):
    if requisition.routing_mode == 'catalogue':
        raise ValidationError('Use category review and approval-group decisions for this request.')
    """Record an approval decision.

    The requisition advances to the next approval level when one exists, and
    is marked approved once the last level has signed off. A request within
    the approving level's authority (DH-005) is marked approved right there.
    Returns the level the requisition now waits on (None when it is fully
    approved).
    """
    if requisition.budget_exception_requested_at:
        raise ValidationError("This request is awaiting exception review.")
    previous_level = deciding_level or requisition.current_level
    parallel = len(current_approval_levels(requisition)) > 1
    # Configured routes require every stage; matrix bands apply to legacy chains.
    if (
        not requisition.workflow_route_id
        and not is_budget_holder_level(previous_level)
        and within_approval_limit(previous_level, requisition)
    ):
        level = None
    else:
        level = next_level(previous_level, requisition)
    if is_budget_holder_level(previous_level):
        # Keep the existing reservation at the Budget Holder stage. Finance
        # still performs its separate validation before its approval decision.
        from .budget import reserve_budget

        holder = reviewer if is_budget_holder(reviewer) else None
        reserve_budget(requisition, holder=holder)
    if parallel and pending_approval_levels(requisition):
        # The caller records this branch before advancing, under the request lock.
        resolve_approval_notifications(requisition)
        return requisition.current_level
    requisition.current_level = level

    if level is None:
        requisition.status = Requisition.Status.APPROVED
        requisition.save(update_fields=["status", "current_level", "updated_at"])
        resolve_approval_notifications(requisition)
        notify_user(
            requisition.requester,
            event=NotificationEvent.GENERAL,
            title="Requisition approved",
            message=f"Your requisition '{requisition.title}' was approved.",
            related=requisition,
        )
        return None

    requisition.save(update_fields=["current_level", "updated_at"])
    resolve_approval_notifications(requisition)
    for pending in pending_approval_levels(requisition):
        alert_approvers(pending, requisition)
    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Approval stage updated",
        message=(
            f"Your requisition '{requisition.title}' was approved at "
            f"'{previous_level.name}' and is now waiting for approval at "
            f"'{level.name}'."
        ),
        related=requisition,
    )
    return level


def reject_requisition(requisition, reason):
    if requisition.routing_mode == 'catalogue':
        raise ValidationError('Use the approval-group decision endpoint for this request.')
    """Reject a requisition for good (DH-007).

    A rejected request does not proceed: it leaves the approval pool, is locked
    and keeps the approver's reason. The requester is told why and, if the need
    still stands, raises a new request.
    """
    from .budget_ledger import release_items
    if requisition.payments.exists():
        raise ValidationError("A paid request cannot be rejected.")
    release_items(requisition)
    requisition.status = Requisition.Status.REJECTED
    requisition.current_level = None
    requisition.budget_reserved_amount = None
    requisition.rejection_reason = reason
    requisition.rejected_at = timezone.now()
    requisition.save(
        update_fields=[
            "status",
            "current_level",
            "rejection_reason",
            "rejected_at",
            "budget_reserved_amount",
            "updated_at",
        ]
    )
    resolve_approval_notifications(requisition)
    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition rejected",
        message=(
            f"Your requisition '{requisition.title}' was rejected: {reason}"
        ),
        related=requisition,
    )


# --------------------------------------------------------------------------
# Return for revision (DH-006)
# --------------------------------------------------------------------------
def is_department_head(user, requisition):
    """Whether ``user`` is the Department Head of the requisition's department.

    Only the head of the requisition's own department may send a request back
    for revision (DH-006). A head cannot return their own request, and an
    inactive head no longer holds the role.
    """
    if user is None or requisition.department_id is None or requisition.shop_id:
        return False
    head = requisition.department.head
    if head is None or not head.is_active:
        return False
    return head.pk == user.pk and requisition.requester_id != user.pk


def return_requisition(requisition, reason):
    if requisition.routing_mode == 'catalogue':
        raise ValidationError('Use the approval-group decision endpoint for this request.')
    """Shared return transition for Department Heads and assigned Budget Holders.

    The requisition leaves the approval pool and waits for the requester to
    correct it. The reason is kept on the request so the requester can see
    exactly what has to change.
    """
    from .budget_ledger import release_items
    if requisition.payments.exists():
        raise ValidationError("A paid request cannot be returned.")
    release_items(requisition)
    requisition.status = Requisition.Status.RETURNED_FOR_REVISION
    requisition.current_level = None
    requisition.budget_reserved_amount = None
    requisition.submitted_at = None
    requisition.return_reason = reason
    requisition.returned_at = timezone.now()
    requisition.save(
        update_fields=[
            "status",
            "current_level",
            "submitted_at",
            "return_reason",
            "returned_at",
            "budget_reserved_amount",
            "updated_at",
        ]
    )
    resolve_approval_notifications(requisition)
    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition returned for revision",
        message=(
            f"Your requisition '{requisition.title}' was returned for revision: "
            f"{reason}"
        ),
        related=requisition,
    )


def receive_requisition(requisition, *, notify_requester=True):
    """Mark an approved requisition as received and awaiting delivery."""
    if requisition.status != Requisition.Status.APPROVED:
        raise ValidationError("Only approved requisitions can be received.")
    requisition.status = Requisition.Status.RECEIVED
    requisition.save(update_fields=["status", "updated_at"])
    if not notify_requester:
        return
    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition received",
        message=(
            f"The goods or services for '{requisition.title}' were received."
        ),
        related=requisition,
    )


# --------------------------------------------------------------------------
# Workflow routes (which path, expedited or standard)
# --------------------------------------------------------------------------
def resolve_workflow_route(requisition, *, scenario_amount=None):
    """Return the route; simulations provide an amount before a request is saved."""
    request_type = (requisition.request_type or "").lower()
    queryset = WorkflowRoute.objects.all()
    if transaction.get_connection().in_atomic_block:
        queryset = queryset.select_for_update()
    candidates = [route for route in queryset.filter(
        is_active=True, is_exception_path=False, is_emergency_path=requisition.is_emergency,
        requisition_type__in=[request_type, 'any'],
    ) if (not route.requester_role or acts_for_role(requisition.requester, route.requester_role))
        and (not route.requester_department_id or route.requester_department_id == requisition.department_id)]
    # Honor active Board-required procurement value bands without altering ordinary
    # request selection. An administrator must configure a matching Board route.
    from evaluations.board_access import is_board_level, requires_board_value
    amount = scenario_amount if scenario_amount is not None else (
        requisition_total(requisition) if requisition.pk is not None else None
    )
    requires_board = amount is not None and requires_board_value(amount)
    if requires_board:
        candidates = [
            route for route in candidates
            if any(is_board_level(stage.approval_level) for stage in
                   route.stages.filter(is_required=True).select_related("approval_level"))
        ]
        if not candidates:
            raise ValidationError({"workflow_route": "This request requires Board approval, but no matching active Board route is configured. Contact the system administrator."})
    candidates.sort(key=lambda route: (route.selection_priority, route.pk))
    if len(candidates) > 1 and candidates[0].selection_priority == candidates[1].selection_priority:
        raise ValidationError({'workflow_route': 'More than one approval route has the same priority. Ask an administrator to set distinct priorities.'})
    return candidates[0] if candidates else None


def apply_emergency_deadline_policy(requisition):
    """Apply the administrator's calendar-day policy before validating submission."""
    from configuration.models import SystemSetting
    from configuration.services import organisation_today
    setting = SystemSetting.objects.filter(key='emergency_deadline_days').first()
    if setting is None or not setting.value.strip():
        return
    try:
        days = int(setting.value)
        if days < 0 or days > 3650:
            raise ValueError
    except (TypeError, ValueError):
        raise ValidationError({'workflow_route': 'The emergency deadline policy is invalid; contact an administrator.'})
    if not requisition.required_date:
        raise ValidationError({'required_date': 'Enter the date the goods or service are needed.'})
    remaining = (requisition.required_date - organisation_today()).days
    if remaining < 0:
        raise ValidationError({'required_date': 'The required date cannot be in the past.'})
    if requisition.is_emergency and remaining > days:
        raise ValidationError({'required_date': f'This date is outside the configured {days}-day emergency period.'})
    if remaining <= days:
        requisition.is_emergency = True


def approver_recipients(route, requisition=None):
    """Return active users whose role matches a stage on ``route``.

    Budget Holder stages are limited to the heads of ``requisition``'s school.
    """

    if route is None:
        return User.objects.none()

    roles = [
        role
        for role in route.stages.values_list("approval_level__role", flat=True)
        if role
    ]
    if not roles:
        return User.objects.none()

    holder_roles = [role for role in roles if is_budget_holder_role(role)]
    step_users = Q(pk__in=[])
    for role in roles:
        if role not in holder_roles:
            step_users |= Q(pk__in=step_role_approvers(role).values("pk"))
    users = User.objects.filter(step_users, is_active=True)
    if not holder_roles:
        return users.distinct()
    holders = budget_holder_users().distinct()
    if requisition is not None:
        holders = User.objects.filter(pk__in=[user.pk for user in budget_holders_for_request(holders, requisition)])
    return User.objects.filter(Q(pk__in=users.values("pk")) | Q(pk__in=holders.values("pk"))).distinct()


def notify_emergency_approvers(requisition, route):
    """Alert the approvers of an emergency requisition immediately.

    Prefers users assigned to the roles on the expedited route; if no matching
    role holders exist, falls back to notifying all administrators.
    """

    title = f"EMERGENCY requisition: {requisition.title}"
    message = (
        f"'{requisition.title}' was submitted as an emergency request and "
        f"requires expedited approval. Justification: "
        f"{requisition.emergency_justification}"
    )

    recipients = approver_recipients(route, requisition).exclude(pk=requisition.requester_id)
    # Current approvers already received their keyed workflow alert above.
    notified = Notification.objects.filter(
        related_type=requisition._meta.label, related_id=str(requisition.pk),
        submission_at=requisition.submitted_at, event=NotificationEvent.APPROVAL_REQUEST,
    ).values_list("recipient_id", flat=True)
    if recipients.exists():
        return notify_users(
            recipients.exclude(pk__in=notified),
            event=NotificationEvent.APPROVAL_REQUEST,
            title=title,
            message=message,
            related=requisition,
            submission_at=requisition.submitted_at,
            deduplication_key=f"emergency:{requisition.pk}:{requisition.submitted_at}",
        )

    return notify_staff(
        event=NotificationEvent.APPROVAL_REQUEST,
        title=title,
        message=message,
        related=requisition,
        exclude_user=requisition.requester,
        exclude_user_ids=notified,
        submission_at=requisition.submitted_at,
        deduplication_key=f"emergency:{requisition.pk}:{requisition.submitted_at}",
    )


def validate_shop_review_route(requisition):
    if not requisition.shop_id:
        return
    if requisition.workflow_route_id:
        steps = [(stage.approval_level, stage.is_required) for stage in _approval_stages(requisition)]
    else:
        steps = [(level, True) for level in ApprovalLevel.objects.filter(is_active=True).order_by("order", "pk")]
    holder_index = next((index for index, (level, _) in enumerate(steps) if is_budget_holder_level(level)), None)
    if holder_index is None or not any(
        required and is_department_head_level(level) for level, required in steps[:holder_index]
    ):
        raise ValidationError({"workflow_route": "Shop requests need a required reviewer step before the Budget Holder."})

    from departments.reviewers import organisational_reviewers

    reviewers = {reviewer.pk for reviewer in organisational_reviewers(requisition)}
    holders = set(shop_budget_holders()
                  .exclude(pk=requisition.requester_id).values_list("pk", flat=True))
    if not reviewers or not holders or len(reviewers | holders) == 1:
        raise ValidationError({"workflow_route": "Assign a shop reviewer and an independent Head of Shops for this request."})


@transaction.atomic
def submit_requisition(requisition, *, request=None):
    """Submit a requisition: set the approval level, the workflow route, and
    tell everyone who needs to know.

    Returns the resolved ``WorkflowRoute`` (may be ``None`` if none is
    configured). Callers must have validated the emergency justification
    first.
    """

    requisition.submitted_at = timezone.now()
    from .budget_ledger import apply_budget_prices
    apply_budget_prices(requisition, request=request)
    route = resolve_workflow_route(requisition)
    if route is None and WorkflowRoute.objects.filter(is_active=True).exists():
        raise ValidationError({'workflow_route': 'No active approval route matches this request. Contact the system administrator.'})
    requisition.workflow_route = route
    validate_shop_review_route(requisition)
    # Resolve the route before selecting and notifying its first approver.
    route_requisition(requisition)
    requisition.save(
        update_fields=["workflow_route", "submitted_at", "is_emergency", "updated_at"]
    )

    return route


# --------------------------------------------------------------------------
# Technical specification delegation (REQ-06)
# --------------------------------------------------------------------------
def pending_specification_delegation(requisition):
    """Return the outstanding specification delegation for ``requisition``."""

    return requisition.specification_delegations.filter(
        status=SpecificationDelegation.Status.PENDING
    ).first()


def notify_delegate_assignment(delegation):
    """Tell the delegate that a request was assigned to them."""

    return notify_user(
        delegation.delegated_to,
        event=NotificationEvent.SPECIFICATION_ASSIGNED,
        title=f"Technical specifications requested: {delegation.requisition.title}",
        message=(
            f"'{delegation.requisition.title}' was delegated to you to complete "
            f"the technical specifications. Note: {delegation.note}"
            if delegation.note
            else (
                f"'{delegation.requisition.title}' was delegated to you to "
                f"complete the technical specifications."
            )
        ),
        related=delegation.requisition,
    )


def notify_requester_specifications_returned(delegation):
    """Tell the requester that the delegate returned the request."""

    return notify_user(
        delegation.delegated_by,
        event=NotificationEvent.SPECIFICATION_RETURNED,
        title=f"Technical specifications completed: {delegation.requisition.title}",
        message=(
            f"'{delegation.requisition.title}' was returned with the technical "
            f"specifications completed. You can now review and submit it."
        ),
        related=delegation.requisition,
    )


class PaymentConflict(APIException):
    status_code = 409
    default_detail = "This transaction reference already belongs to a different payment confirmation."
    default_code = "payment_conflict"


def _payable_unit_cost(item):
    """A line's estimate, or its catalogue item's approved price when it was raised without one."""
    cost = item.estimated_unit_cost
    if (cost is None or cost <= 0) and item.catalogue_item_id:
        cost = item.catalogue_item.unit_price
    return cost if cost is not None and cost > 0 and item.quantity > 0 else None


def unpriced_payment_lines(requisition):
    return [item.display_name for item in requisition.items.select_related("catalogue_item")
            if _payable_unit_cost(item) is None]


def payment_summary(requisition):
    """Financial totals without altering approval or delivery workflow state.

    The most that can be paid is what purchase orders are held to: the request's approval,
    raised to any higher award amount Finance approved.
    """
    from .award_budget import revised_amount

    items = list(requisition.items.select_related("catalogue_item"))
    costs = [_payable_unit_cost(item) for item in items]
    approved = requisition.budget_reserved_amount
    if approved is None and items and None not in costs:
        approved = sum((cost * item.quantity for cost, item in zip(costs, items)), Decimal("0.00"))
    revised = revised_amount(requisition)
    if revised is not None:
        approved = max(approved, revised) if approved is not None else revised
    paid = sum((payment.amount for payment in requisition.payments.all()), Decimal("0.00"))
    return {
        "approved_amount": approved,
        "paid_amount": paid,
        "outstanding_amount": approved - paid if approved is not None else None,
    }


def _existing_payment_confirmation(payment, requisition_id, data):
    """An identical retry returns its original record; conflicting reuse fails."""
    fields = (
        "amount", "currency", "payment_date", "payment_method", "supplier_name", "notes", "evidence_sha256",
    )
    if payment.requisition_id != requisition_id or any(getattr(payment, field) != data[field] for field in fields):
        raise PaymentConflict()
    if not payment.invoice_check:
        from invoices.services import payment_invoice_check

        earlier_payments = payment.requisition.payments.filter(
            Q(confirmed_at__lt=payment.confirmed_at)
            | Q(confirmed_at=payment.confirmed_at, pk__lte=payment.pk),
        )
        paid = sum((record.amount for record in earlier_payments), Decimal("0.00"))
        payment.invoice_check = payment_invoice_check(requisition_id, paid)
    return payment, False


def confirm_completed_payment(data, *, request):
    """Record a completed transaction, not a request to send money.

    Requisition locking serializes partial payments and prevents overpayment.
    The unique transaction constraint handles duplicates across requisitions.
    Files are private and removed if any database/audit/notification step fails.
    """
    if not CanAccessFinance().has_permission(request, None):
        raise PermissionDenied("Finance access is required.")
    from invoices.services import payment_invoice_check
    from configuration.services import get_setting

    requisition_id = int(data["procurement_reference"][4:])
    evidence_name = None
    storage = RequisitionPayment._meta.get_field("evidence").storage
    try:
        with transaction.atomic():
            try:
                requisition = Requisition.objects.select_for_update().get(pk=requisition_id)
            except Requisition.DoesNotExist:
                raise NotFound("The referenced requisition does not exist.")
            if requisition.requester_id == request.user.pk:
                raise PermissionDenied("You cannot confirm payment of your own procurement request.")
            if requisition.fulfilment_group_id:
                from .catalogue_workflow import validate_fulfilment
                validate_fulfilment(requisition)
            existing = RequisitionPayment.objects.filter(
                transaction_reference__iexact=data["transaction_reference"],
            ).select_related("requisition").first()
            if existing is not None:
                return _existing_payment_confirmation(existing, requisition_id, data)
            if requisition.status not in _APPROVED_STATUSES:
                raise ValidationError({"procurement_reference": "Payment can only be confirmed after all procurement approval stages are complete."})
            totals = payment_summary(requisition)
            if totals["approved_amount"] is None:
                unpriced = unpriced_payment_lines(requisition)
                raise ValidationError({"amount": (
                    "The approved amount for this request is unknown, so the payment cannot be checked against it. "
                    + (f"These items have no estimated cost or catalogue price: {', '.join(unpriced)}. "
                       if unpriced else "The request has no items. ")
                    + "Set a price on the catalogue item, or a cost on the request line."
                )})
            if data["amount"] > totals["outstanding_amount"]:
                raise ValidationError({"amount": "The payment exceeds the remaining approved procurement amount."})
            paid = totals["paid_amount"] + data["amount"]
            invoice_check = payment_invoice_check(requisition_id, paid)
            if get_setting("payments.require_verified_invoice", False) and invoice_check["status"] != "OK":
                message = {
                    "NO_PURCHASE_ORDER": "A purchase order is required before confirming this payment.",
                    "NO_VERIFIED_INVOICE": "Verify an invoice for the purchase order before confirming payment.",
                    "EXCEEDS_VERIFIED_INVOICES": "The cumulative payment would exceed the verified invoice total.",
                }[invoice_check["status"]]
                raise ValidationError({"invoice_check": {**invoice_check, "detail": message}})
            before = snapshot(requisition)
            fields = (
                "supplier_name", "amount", "currency", "payment_date", "payment_method",
                "transaction_reference", "notes", "evidence_sha256",
            )
            payment = RequisitionPayment(
                requisition=requisition, confirmed_by=request.user,
                evidence_original_name=data["evidence"].name, invoice_check=invoice_check,
                **{field: data[field] for field in fields},
            )
            # Claim the transaction reference before writing any file. The planned
            # UUID path satisfies the nonempty evidence constraint within this transaction.
            payment.evidence.name = payment.evidence.field.generate_filename(payment, data["evidence"].name)
            payment.save(force_insert=True)
            from .budget_ledger import allocate_payment
            allocate_payment(payment, list(requisition.items.select_related("catalogue_item")))
            evidence_name = payment.evidence.name
            evidence_name = storage.save(evidence_name, data["evidence"])
            if evidence_name != payment.evidence.name:
                payment.evidence.name = evidence_name
                payment.save(update_fields=["evidence"])
            requisition.payment_status = (
                Requisition.PaymentStatus.PAID if paid == totals["approved_amount"]
                else Requisition.PaymentStatus.PARTIALLY_PAID
            )
            requisition.save(update_fields=["payment_status", "updated_at"])
            record_audit(
                action=AuditLog.Action.CREATE, module="finance", request=request,
                instance=payment, details=f"Completed payment confirmed for {payment.procurement_reference}.",
                changes={
                    "amount": str(payment.amount), "currency": payment.currency,
                    "transaction_reference": payment.transaction_reference,
                    "evidence_sha256": payment.evidence_sha256,
                    "invoice_check": invoice_check,
                },
            )
            record_audit(
                action=AuditLog.Action.UPDATE, module="requisitions", request=request,
                instance=requisition, details="Procurement financial status updated after payment confirmation.",
                changes=diff(before, snapshot(requisition)),
            )
            notify_user(
                requisition.requester, event=NotificationEvent.GENERAL,
                title="Payment confirmed",
                message=(f"Payment of {payment.amount} {payment.currency} was confirmed for "
                         f"'{requisition.title}'. Financial status: {requisition.get_payment_status_display()}."),
                related=requisition,
            )
            return payment, True
    except Exception as error:
        if evidence_name is not None:
            storage.delete(evidence_name)
        if isinstance(error, IntegrityError):
            # Another requisition may have claimed the bank reference concurrently.
            existing = RequisitionPayment.objects.filter(
                transaction_reference__iexact=data["transaction_reference"],
            ).select_related("requisition").first()
            if existing is not None:
                return _existing_payment_confirmation(existing, requisition_id, data)
        raise
