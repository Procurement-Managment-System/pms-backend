"""Finance document visibility follows the actual requisition approval round."""

from django.db.models import Exists, F, OuterRef, Q
from rest_framework.exceptions import ValidationError

from core.permissions import FINANCE_ROLE_PATTERN

from .models import Requisition, RequisitionReview
from .services import _APPROVED_STATUSES, current_approval_levels, is_finance_level


def finance_document_requisitions(queryset):
    finance_approval = RequisitionReview.objects.filter(
        requisition_id=OuterRef("pk"),
        created_at__gte=OuterRef("submitted_at"),
        level__role__iregex=FINANCE_ROLE_PATTERN,
        decision=RequisitionReview.Decision.APPROVED,
    )
    # Resolve only candidates at a parallel step using the runtime route validator.
    parallel_candidates = queryset.filter(
        status=Requisition.Status.SUBMITTED,
        workflow_route__stages__is_parallel=True,
        workflow_route__stages__approval_level_id=F("current_level_id"),
    ).exclude(current_level__role__iregex=FINANCE_ROLE_PATTERN).select_related("workflow_route", "current_level")
    parallel_ids = []
    for requisition in parallel_candidates:
        try:
            levels = current_approval_levels(requisition)
        except ValidationError:
            continue
        if any(is_finance_level(level) for level in levels):
            parallel_ids.append(requisition.pk)

    return queryset.filter(
        Q(status__in=_APPROVED_STATUSES)
        | (
            Q(status=Requisition.Status.SUBMITTED)
            & (Q(current_level__role__iregex=FINANCE_ROLE_PATTERN) | Q(Exists(finance_approval)) | Q(pk__in=parallel_ids))
        ),
    )
