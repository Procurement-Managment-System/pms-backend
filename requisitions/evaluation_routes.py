"""Validation shared by the evaluation and direct response routes."""
from rest_framework.exceptions import PermissionDenied, ValidationError

from .models import ConflictOfInterestDeclaration, Requisition, Solicitation, SupplierQuote
from .negotiations import ensure_quote_negotiations_resolved
from .sourcing import ensure_responses_reviewable


def check_officer(requisition, user):
    if requisition.is_archived or requisition.status != Requisition.Status.APPROVED:
        raise ValidationError({"requisition": "An active approved requisition is required."})
    if requisition.requester_id == user.pk or not ConflictOfInterestDeclaration.objects.filter(
        requisition=requisition, declared_by=user, status=ConflictOfInterestDeclaration.Declaration.NONE,
    ).exists():
        raise PermissionDenied("An independent officer with a no-conflict declaration is required.")


def competitive_document(requisition, document, user):
    if document is None:
        documents = list(requisition.solicitations.all()[:2])
        if not documents:
            return None  # Historical standalone evaluation records.
        if len(documents) > 1:
            raise ValidationError({"solicitation": "Choose the sourcing document to evaluate."})
        document = documents[0]
    if document.requisition_id != requisition.pk or document.invitation_mode == Solicitation.InvitationMode.DIRECT:
        raise ValidationError({"solicitation": "Choose a competitive tender for this requisition."})
    ensure_responses_reviewable(document)
    check_officer(requisition, user)
    committee = getattr(document, "evaluation_committee", None)
    if document.bid_evaluations.exists() or document.awards.filter(status="FINALIZED").exists():
        raise ValidationError({"solicitation": "Results have already been submitted for this tender."})
    if committee and committee.assignments.filter(status__in=["INVITED", "OPENED", "IN_PROGRESS", "SUBMITTED"]).exists():
        raise ValidationError({"solicitation": "This tender has an assigned evaluation committee."})
    if not SupplierQuote.objects.filter(invitation__solicitation=document, status__in=[
        SupplierQuote.Status.SUBMITTED, SupplierQuote.Status.UNDER_EVALUATION,
    ]).exists():
        raise ValidationError({"solicitation": "No active supplier responses to evaluate."})
    return document


def check_direct_response(document, user):
    ensure_responses_reviewable(document)
    check_officer(document.requisition, user)
    ensure_quote_negotiations_resolved(document.requisition_id)
    if document.invitations.count() != 1 or document.awards.filter(status="FINALIZED").exists():
        raise ValidationError({"solicitation": "A single unawarded direct invitation is required."})


def check_award_authority(document, user, evaluation=None):
    from core.permissions import is_cfo
    from evaluations.models import CommitteeAssignment

    if document.invitation_mode == Solicitation.InvitationMode.DIRECT:
        return
    if not is_cfo(user):
        raise PermissionDenied("Only the CFO can decide a competitive supplier award.")
    if (document.requisition.requester_id == user.pk or document.request_links.filter(requisition__requester=user).exists()
            or (evaluation and evaluation.evaluated_by_id == user.pk)):
        raise PermissionDenied("The requester or evaluator cannot approve their own award.")
    if document.requisition.coi_declarations.filter(declared_by=user).exclude(status="none").exists():
        raise PermissionDenied("A conflict or recusal prevents this award.")
    if document.invitations.filter(supplier__accounts__user=user).exists() or (
            user.email and document.invitations.filter(email__iexact=user.email).exists()):
        raise PermissionDenied("An invited supplier cannot approve an award.")
    if user.email and CommitteeAssignment.objects.filter(
        committee__solicitation=document, member__email__iexact=user.email,
    ).exclude(status="REVOKED").exists():
        raise PermissionDenied("Committee participants cannot approve the award.")


def notify_evaluation(evaluation):
    from notifications.services import notify_users
    from shared_auth.grants import CFO_PERMISSION, PROCUREMENT_OFFICER_PERMISSION, users_with_permission

    if not evaluation.solicitation_id:
        return
    for permission in (CFO_PERMISSION, PROCUREMENT_OFFICER_PERMISSION):
        notify_users(
            users_with_permission(permission).distinct(), event="general",
            title="Supplier recommendation awaiting CFO award" if evaluation.recommendation in ("award", "review") else "Evaluation results available",
            message=f"{evaluation.solicitation.reference} - {evaluation.get_source_display()}: {evaluation.get_recommendation_display()}",
            related=evaluation, deduplication_key=f"bid-evaluation:{evaluation.pk}:{permission}",
        )
