from django.db.models import Q
from django.conf import settings

from shared_auth.grants import REVIEW_PERMISSION, assignable_staff, shop_reviewers
from .models import ReviewerAssignment


def section_ancestors(section, school_id):
    ancestors = []
    while section and section.school_id == school_id and section.pk not in ancestors:
        ancestors.append(section.pk)
        section = section.parent
    return ancestors


def auth_reviewer_assignments():
    """Active reviewer scopes synced from GreenHill Auth.

    A school reviewer is someone with the Reviewer role placed at that school
    (optionally in a department) in Auth. Scopes added by hand in PMS before
    this rule are ignored.
    """
    return ReviewerAssignment.objects.filter(
        is_active=True, assignment_source=ReviewerAssignment.AssignmentSource.AUTH,
    )


def reviewer_scopes(user):
    """``user``'s Auth-synced reviewer scopes; none without a current Reviewer grant."""
    if not user or not user.pk or not user.is_active:
        return ReviewerAssignment.objects.none()
    if not assignable_staff(REVIEW_PERMISSION).filter(pk=user.pk).exists():
        return ReviewerAssignment.objects.none()
    return auth_reviewer_assignments().filter(user=user)


def reviewer_assignments_for_request(requisition):
    ancestors = section_ancestors(requisition.section, requisition.school_id)
    assignments = auth_reviewer_assignments().filter(user__is_active=True)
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

        reviewers = shop_reviewers(requisition.shop).exclude(pk=requisition.requester_id)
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
