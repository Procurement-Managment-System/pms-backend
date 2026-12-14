from django.db.models import Q
from django.conf import settings

from shared_auth.grants import REVIEW_PERMISSION, assignable_staff
from .models import ReviewerAssignment


def section_ancestors(section, school_id):
    ancestors = []
    while section and section.school_id == school_id and section.pk not in ancestors:
        ancestors.append(section.pk)
        section = section.parent
    return ancestors


def reviewer_assignments_for_request(requisition):
    ancestors = section_ancestors(requisition.section, requisition.school_id)
    assignments = ReviewerAssignment.objects.filter(user__is_active=True, is_active=True)
    if settings.PMS_SSO_ENABLED:
        assignments = assignments.filter(
            user_id__in=assignable_staff(REVIEW_PERMISSION).values("pk"),
        )
    return assignments.filter(
        Q(department__isnull=True) | Q(department_id=requisition.department_id),
        Q(school__isnull=True) | Q(school_id=requisition.school_id),
        Q(section__isnull=True) | Q(section_id__in=ancestors),
    ).exclude(user_id=requisition.requester_id)


def organisational_reviewers(requisition):
    if requisition.shop_id:
        from requisitions.services import SHOP_BUDGET_HOLDER_ROLE

        reviewers = requisition.shop.reviewers.filter(is_active=True).exclude(pk=requisition.requester_id)
        holders = list(reviewers.model.objects.filter(
            is_active=True, groups__name__iexact=SHOP_BUDGET_HOLDER_ROLE,
        ).exclude(pk=requisition.requester_id).values_list("pk", flat=True)[:2])
        if len(holders) == 1:
            reviewers = reviewers.exclude(pk=holders[0])
        return list(reviewers)
    department = requisition.department
    if department is None or not department.is_active or department.activation_pending:
        return []
    reviewers = {
        assignment.user_id: assignment.user
        for assignment in reviewer_assignments_for_request(requisition).select_related("user")
    }
    head = department.head
    if head and head.is_active and head.pk != requisition.requester_id:
        reviewers[head.pk] = head
    return list(reviewers.values())
