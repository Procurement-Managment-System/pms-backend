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
