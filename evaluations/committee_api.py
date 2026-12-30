"""Solicitation-scoped evaluation committee API and calculations."""
import hashlib
import secrets
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from configuration.services import format_kampala_datetime
from core.email import email_transport_configured, send_procurement_mail as send_mail
from core.permissions import CanAccessProcurement
from shared_auth.grants import PROCUREMENT_MANAGER_PERMISSION, non_approver_ids, users_with_permission
from notifications.models import NotificationEvent
from notifications.services import notify_users
from requisitions.models import BidEvaluation, Solicitation, SupplierQuote
from suppliers.models import SupplierAccount

from .models import (
    CommitteeAssignment, CommitteeDeclaration, CommitteeMemberRecommendation,
    CommitteeRecommendation, CommitteeScore, EvaluationAccessToken,
    EvaluationCommittee, EvaluationCommitteeMember, EvaluationCriterion,
)
from .permissions import IsNotSupplierOrStoreManager

CENT = Decimal("0.01")
EMAIL_NOT_SET_UP = "Email is not set up on this server."


class CommitteeResponseSchemaSerializer(serializers.Serializer):
    response = serializers.JSONField()


def _audit(request, action, obj, detail):
    record_audit(action=action, module="evaluations", request=request, instance=obj, details=detail)


def _procurement_users():
    return users_with_permission(PROCUREMENT_MANAGER_PERMISSION).exclude(pk__in=non_approver_ids()).distinct()


def _notify_procurement(event, title, message, related):
    notify_users(_procurement_users(), event=event, title=title, message=message, related=related)


def _error(code, message, http_status=status.HTTP_400_BAD_REQUEST):
    return Response({"code": code, "detail": message}, status=http_status)


def _committee(solicitation_id, *, create=False):
    solicitation = Solicitation.objects.filter(pk=solicitation_id).select_related("requisition", "procurement_rule").first()
    if not solicitation:
        return None, _error("not_found", "Solicitation not found.", 404)
    if solicitation.invitation_mode == Solicitation.InvitationMode.DIRECT:
        return None, _error("direct_procurement", "Direct responses go to purchase orders.", 409)
    if solicitation.status != Solicitation.Status.PUBLISHED:
        return None, _error("solicitation_not_closed", "The solicitation must be published and closed before evaluation.", 409)
    now = timezone.now()
    if solicitation.closing_at > now or (solicitation.opening_at and solicitation.opening_at > now):
        return None, _error("solicitation_not_closed", "The solicitation must be published and closed before evaluation.", 409)
    if create:
        committee, _ = EvaluationCommittee.objects.get_or_create(
            solicitation=solicitation,
            defaults={
                "deadline": solicitation.closing_at + timedelta(days=7),
                "minimum_members": getattr(solicitation.procurement_rule, "minimum_evaluation_committee_members", 3),
            },
        )
        return committee, None
    committee = EvaluationCommittee.objects.filter(solicitation=solicitation).first()
    if committee is None:
        committee, _ = EvaluationCommittee.objects.get_or_create(
            solicitation=solicitation,
            defaults={"deadline": solicitation.closing_at + timedelta(days=7)},
        )
    return committee, None


def _quote_queryset(committee):
    return SupplierQuote.objects.filter(
        invitation__solicitation=committee.solicitation,
    )


def _quotes(committee):
    return list(_quote_queryset(committee).select_related("invitation__supplier").prefetch_related("lines").order_by("pk"))


def _bidder_names(committee):
    return [
        {"id": supplier_id, "name": name}
        for supplier_id, name in _quote_queryset(committee)
        .order_by("invitation__supplier__name", "invitation__supplier_id")
        .values_list("invitation__supplier_id", "invitation__supplier__name").distinct()
    ]


def _delivery_requirement(requisition):
    return {
        "id": requisition.pk,
        "title": requisition.title,
        "required_date": requisition.required_date.isoformat() if requisition.required_date else None,
    }


def _section_score(assignment, quote, section):
    criteria = list(assignment.committee.criteria.filter(section=section))
    if not criteria:
        return None
    score_map = {row.criterion_id: row.score for row in assignment.scores.filter(quote=quote)}
    if any(c.pk not in score_map for c in criteria):
        return None
    value = sum((c.weight * score_map[c.pk] for c in criteria), Decimal("0")) / Decimal("100")
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _assignment_scores(assignment, quote):
    tech = _section_score(assignment, quote, EvaluationCriterion.Section.TECHNICAL)
    comm = _section_score(assignment, quote, EvaluationCriterion.Section.COMMERCIAL)
    if tech is None and assignment.committee.technical_weight:
        return None
    if comm is None and assignment.committee.commercial_weight:
        return None
    tech = tech or Decimal("0")
    comm = comm or Decimal("0")
    total = ((assignment.committee.technical_weight * tech + assignment.committee.commercial_weight * comm) / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
    return tech, comm, total


def _consolidated(committee):
    quotes = _quotes(committee)
    assignments = list(committee.assignments.filter(status=CommitteeAssignment.Status.SUBMITTED).prefetch_related("scores", "recommendation"))
    rows = []
    for quote in quotes:
        member_values = [v for a in assignments if (v := _assignment_scores(a, quote)) is not None]
        if not member_values:
            continue
        mean = lambda i: (sum((v[i] for v in member_values), Decimal("0")) / len(member_values)).quantize(CENT, rounding=ROUND_HALF_UP)
        rows.append({
            "quote": quote.pk,
            "supplier_name": quote.invitation.supplier.name,
            "amount": str(quote.amount), "currency": quote.currency,
            "technical_score": str(mean(0)), "commercial_score": str(mean(1)),
            "weighted_total": str(mean(2)), "evaluator_count": len(member_values),
            "award_votes": CommitteeMemberRecommendation.objects.filter(
                assignment__in=[a.pk for a in assignments], decision="award", quote=quote
            ).count(),
        })
    rows.sort(key=lambda r: (-Decimal(r["weighted_total"]), r["quote"]))
    for index, row in enumerate(rows, start=1):
        row["rank"] = index
    return rows


def _status(committee):
    assignments = list(committee.assignments.all())
    active = [a for a in assignments if a.status != CommitteeAssignment.Status.REVOKED]
    submitted_count = sum(a.status == CommitteeAssignment.Status.SUBMITTED for a in active)
    if hasattr(committee, "recommendation"):
        return "RECOMMENDED"
    if active and all(a.status in (CommitteeAssignment.Status.SUBMITTED, CommitteeAssignment.Status.RECUSED) for a in active) and submitted_count >= committee.minimum_members:
        return "COMPLETE"
    if active:
        return "IN_PROGRESS"
    return "SETUP" if committee.criteria.exists() else "NOT_STARTED"


def _declaration_payload(assignment):
    declaration = CommitteeDeclaration.objects.filter(assignment=assignment).first()
    if declaration is None or declaration.declared_at is None:
        return {"status": "none", "details": "", "declared_at": None}
    return {"status": declaration.status, "details": declaration.details,
            "declared_at": declaration.declared_at.isoformat() if declaration.declared_at else None}


def _overview(committee):
    solicitation = committee.solicitation
    assignments = []
    for a in committee.assignments.select_related("member").prefetch_related("access_tokens"):
        token = a.access_tokens.order_by("-created_at").first()
        reco = getattr(a, "recommendation", None)
        score_rows = []
        if a.status == CommitteeAssignment.Status.SUBMITTED:
            score_rows = [{"quote": s.quote_id, "criterion": s.criterion_id, "score": str(s.score), "comment": s.comment}
                          for s in a.scores.all()]
        assignments.append({
            "id": a.pk, "member_name": a.member.full_name, "member_email": a.member.email,
            "status": ("EXPIRED" if token and token.is_expired and a.status not in ["SUBMITTED", "RECUSED", "REVOKED"] else a.status),
            "invited_at": a.invited_at.isoformat(), "last_sent_at": a.last_sent_at.isoformat() if a.last_sent_at else None,
            "link_expires_at": a.link_expires_at.isoformat(), "delivery_status": a.delivery_status,
            "declaration": _declaration_payload(a), "submitted_at": a.submitted_at.isoformat() if a.submitted_at else None,
            "recommendation": ({"decision": reco.decision, "quote": reco.quote_id, "justification": reco.justification} if reco else None),
            "scores": score_rows,
        })
    recommendation = getattr(committee, "recommendation", None)
    excluded = {entry["member_email"].lower() for entry in assignments}
    excluded.update(email.lower() for email in solicitation.invitations.values_list("email", flat=True))
    excluded.add((solicitation.requisition.requester.email or "").lower())
    excluded.update(email.lower() for email in solicitation.request_links.values_list("requisition__requester__email", flat=True) if email)
    return {
        "available_members": [
            member for member in EvaluationCommitteeMember.objects.filter(is_active=True).values("full_name", "email")
            if member["email"].lower() not in excluded
        ],
        "solicitation": {"id": solicitation.pk, "reference": solicitation.reference, "title": solicitation.title or solicitation.requisition.title,
                         "kind": solicitation.kind, "closing_at": solicitation.closing_at.isoformat()},
        "status": _status(committee), "technical_weight": str(committee.technical_weight),
        "commercial_weight": str(committee.commercial_weight),
        "criteria": [{"id": c.pk, "section": c.section, "name": c.name, "weight": str(c.weight), "guidance": c.guidance} for c in committee.criteria.all()],
        "criteria_locked": committee.criteria_locked_at is not None,
        "deadline": committee.deadline.isoformat() if committee.deadline else None,
        "minimum_members": committee.minimum_members, "assignments": assignments,
        "consolidated": _consolidated(committee),
        "recommendation": ({"bid_evaluation": recommendation.bid_evaluation_id, "decision": recommendation.decision, "quote": recommendation.quote_id,
                            "justification": recommendation.justification, "recorded_at": recommendation.recorded_at.isoformat()}
                           if recommendation else None),
    }


def _token_record(token):
    return EvaluationAccessToken.objects.select_related(
        "assignment__committee__solicitation__requisition", "assignment__member"
    ).filter(token_hash=hashlib.sha256(token.encode()).hexdigest()).first()


def _resolve_token(token):
    row = _token_record(token)
    if not row or not row.assignment_id:
        return None, _error("invalid_link", "This evaluation link is invalid.", 404)
    if row.revoked_at:
        return None, _error("link_revoked", "This evaluation link has been revoked.", 410)
    if row.is_expired:
        return None, _error("link_expired", "This evaluation link has expired.", 410)
    if not row.assignment.member.is_active:
        return None, _error("invalid_link", "This evaluation link is invalid.", 404)
    return row, None


def _member_payload(assignment):
    committee = assignment.committee
    solicitation = committee.solicitation
    decl = CommitteeDeclaration.objects.filter(assignment=assignment).first()
    can_view = bool(decl and decl.declared_at and decl.status == "none")
    requisition = solicitation.requisition
    requests = [requisition, *(
        link.requisition for link in solicitation.request_links
        .exclude(requisition_id=requisition.pk).select_related("requisition")
    )]
    scores = [{"quote": s.quote_id, "criterion": s.criterion_id, "score": str(s.score), "comment": s.comment}
              for s in assignment.scores.all()]
    reco = getattr(assignment, "recommendation", None)
    quote_rows = []
    if can_view:
        for quote in _quotes(committee):
            quote_rows.append({
                "id": quote.pk, "reference": quote.reference, "supplier_name": quote.invitation.supplier.name,
                "amount": str(quote.amount), "currency": quote.currency, "response": quote.response,
                "submitted_at": quote.submitted_at.isoformat(), "valid_until": quote.valid_until.isoformat() if quote.valid_until else None,
                "delivery_days": quote.delivery_days, "delivery_date": quote.delivery_date.isoformat() if quote.delivery_date else None,
                "delivery_terms": quote.delivery_terms, "payment_terms": quote.payment_terms,
                "lines": [{"line_key": l.line_key, "quantity": l.quantity, "unit_price": str(l.unit_price), "line_total": str(l.line_total)} for l in quote.lines.all()],
            })
    return {
        "id": assignment.pk, "status": assignment.status, "member_name": assignment.member.full_name,
        "link_expires_at": assignment.link_expires_at.isoformat(), "deadline": committee.deadline.isoformat() if committee.deadline else None,
        "solicitation": {"reference": solicitation.reference, "title": solicitation.title or solicitation.requisition.title,
                         "kind": solicitation.kind, "closing_at": solicitation.closing_at.isoformat(), "instructions": solicitation.instructions},
        "requisition": _delivery_requirement(requisition),
        "delivery_requirements": [_delivery_requirement(item) for item in requests],
        "technical_weight": str(committee.technical_weight), "commercial_weight": str(committee.commercial_weight),
        "criteria": [{"id": c.pk, "section": c.section, "name": c.name, "weight": str(c.weight), "guidance": c.guidance} for c in committee.criteria.all()],
        "declaration": ({"status": decl.status, "details": decl.details, "declared_at": decl.declared_at.isoformat() if decl.declared_at else None}
                        if decl else {"status": "none", "details": "", "declared_at": None}),
        "bidders": _bidder_names(committee) if not decl or decl.declared_at is None else [],
        "quotes": quote_rows, "scores": scores,
        "recommendation": ({"decision": reco.decision, "quote": reco.quote_id, "justification": reco.justification} if reco else None),
        "submitted_at": assignment.submitted_at.isoformat() if assignment.submitted_at else None,
    }


def _send_invite(assignment, request, *, resend=False):
    now = timezone.now()
    if resend and assignment.link_expires_at <= now:
        assignment.link_expires_at = now + timedelta(days=7)
    raw = secrets.token_urlsafe(32)
    expires = assignment.link_expires_at
    EvaluationAccessToken.objects.filter(assignment=assignment, revoked_at__isnull=True).update(revoked_at=now)
    EvaluationAccessToken.objects.create(
        assignment=assignment, token=None, token_hash=hashlib.sha256(raw.encode()).hexdigest(), expires_at=expires,
    )
    url = f"{settings.FRONTEND_URL.rstrip('/')}/committee-evaluation/{raw}"
    subject = f"Evaluation committee invitation: {assignment.committee.solicitation.reference}"
    deadline = format_kampala_datetime(assignment.committee.deadline) if assignment.committee.deadline else "Not specified"
    details = (
        f"You have been invited to evaluate bids for {assignment.committee.solicitation.reference}.\n"
        f"Deadline: {deadline}\nLink expires: {format_kampala_datetime(expires)}"
    )
    name = (getattr(assignment.member, "full_name", "") or "").strip() or "committee member"
    greeting = f"Dear {name},"
    instructions = (
        "Open the link, review the supplier list, state any conflict of interest, then score the bids.\n"
        "This link is personal. Please do not forward it.\n"
        "If you were not expecting this invitation, you can ignore this email or contact the procurement office."
    )
    body = "\n\n".join((greeting, details, url, instructions, "GreenHill Procurement"))
    try:
        if not email_transport_configured():
            # Do not report a console-only "delivery" as sent; Procurement can resend later.
            raise RuntimeError(EMAIL_NOT_SET_UP)
        sent = send_mail(
            subject, body, settings.DEFAULT_FROM_EMAIL, [assignment.member.email], fail_silently=False,
            branding={
                "title": "Evaluation committee invitation",
                "greeting": greeting,
                "body": f"{details}\n\n{instructions}",
                "action_url": url,
                "action_label": "Open evaluation",
            },
        )
        if not sent:
            raise RuntimeError("Email provider did not accept the invitation.")
        assignment.delivery_status = CommitteeAssignment.DeliveryStatus.SENT
        assignment.last_error = ""
    except Exception as exc:  # email delivery must be reflected on the assignment
        assignment.delivery_status = CommitteeAssignment.DeliveryStatus.FAILED
        assignment.last_error = str(exc)[:255]
        _notify_procurement(NotificationEvent.COMMITTEE_INVITATION_FAILED, "Committee invitation failed",
                            f"Could not email {assignment.member.email}: {assignment.last_error}", assignment.committee)
    assignment.last_sent_at = now
    assignment.save(update_fields=["delivery_status", "last_error", "last_sent_at"])
    _audit(request, AuditLog.Action.UPDATE if resend else AuditLog.Action.CREATE, assignment,
           "Committee invitation resent." if resend else "Committee member invited.")


def process_committee_reminders(*, now=None):
    """Email one reminder two days before an outstanding committee deadline."""
    now = now or timezone.now()
    sent = 0
    candidates = CommitteeAssignment.objects.filter(
        reminder_sent_at__isnull=True,
        committee__deadline__date=(now + timedelta(days=2)).date(),
    ).exclude(status__in=["SUBMITTED", "RECUSED", "REVOKED"]).select_related(
        "member", "committee__solicitation",
    )
    configured = email_transport_configured()
    for assignment in candidates:
        if not configured:
            # The job repeats every few minutes; tell Procurement once per assignment.
            assignment.last_error = EMAIL_NOT_SET_UP
            assignment.delivery_status = CommitteeAssignment.DeliveryStatus.FAILED
            assignment.save(update_fields=["last_error", "delivery_status"])
            notify_users(
                _procurement_users(), event=NotificationEvent.COMMITTEE_INVITATION_FAILED,
                title="Committee reminder failed",
                message=f"Could not email {assignment.member.email}: {EMAIL_NOT_SET_UP}",
                related=assignment.committee,
                deduplication_key=f"committee-reminder-email-not-set-up:{assignment.pk}",
            )
            continue
        try:
            subject = f"Reminder: committee evaluation due {assignment.committee.solicitation.reference}"
            body = (f"Please complete your evaluation for {assignment.committee.solicitation.reference}. "
                    f"Your existing secure link remains valid until {format_kampala_datetime(assignment.link_expires_at)}.\n"
                    f"Evaluation deadline: {format_kampala_datetime(assignment.committee.deadline)}\n"
                    "Use the secure link in your earlier invitation email.\n"
                    "If you cannot find your invitation email, ask the procurement office to resend it.")
            if not send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [assignment.member.email], fail_silently=False):
                raise RuntimeError("Email provider did not accept the reminder.")
            assignment.reminder_sent_at = now
            assignment.save(update_fields=["reminder_sent_at"])
            sent += 1
        except Exception as exc:
            assignment.last_error = str(exc)[:255]
            assignment.delivery_status = CommitteeAssignment.DeliveryStatus.FAILED
            assignment.save(update_fields=["last_error", "delivery_status"])
            _notify_procurement(NotificationEvent.COMMITTEE_INVITATION_FAILED, "Committee reminder failed",
                                f"Could not email {assignment.member.email}: {assignment.last_error}", assignment.committee)
    return sent


class CommitteeOverviewView(APIView):
    permission_classes = [CanAccessProcurement]

    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request, pk):
        committee, error = _committee(pk, create=True)
        return error or Response(_overview(committee))


class CommitteeCriteriaView(APIView):
    permission_classes = [CanAccessProcurement]

    @extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def put(self, request, pk):
        committee, error = _committee(pk, create=True)
        if error:
            return error
        if committee.criteria_locked_at:
            return _error("criteria_locked", "Criteria are locked after an evaluator opens their link.", 409)
        try:
            tech, comm = Decimal(str(request.data["technical_weight"])), Decimal(str(request.data["commercial_weight"]))
            criteria = request.data["criteria"]
            if tech < 0 or comm < 0 or tech + comm != 100:
                raise ValueError
            grouped = {"technical": Decimal("0"), "commercial": Decimal("0")}
            for item in criteria:
                section, weight = item["section"], Decimal(str(item["weight"]))
                if section not in grouped or weight < 0 or not item["name"].strip():
                    raise ValueError
                grouped[section] += weight
            for section, section_weight in (("technical", tech), ("commercial", comm)):
                if section_weight and (grouped[section] != 100 or not any(c["section"] == section for c in criteria)):
                    raise ValueError
                if not section_weight and grouped[section] != 0:
                    raise ValueError
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return _error("invalid_criteria", "Section weights must total 100, and each weighted section's criteria must total 100.")
        committee.technical_weight, committee.commercial_weight = tech, comm
        if "deadline" in request.data:
            raw_deadline = request.data["deadline"]
            parsed_deadline = parse_datetime(raw_deadline) if raw_deadline else None
            if raw_deadline and parsed_deadline is None:
                return _error("invalid_deadline", "Deadline must be a valid ISO date-time.")
            committee.deadline = parsed_deadline
        committee.save()
        committee.criteria.all().delete()
        for order, item in enumerate(criteria):
            EvaluationCriterion.objects.create(committee=committee, section=item["section"], name=item["name"].strip(),
                                               weight=item["weight"], guidance=item.get("guidance", ""), order=order)
        _audit(request, AuditLog.Action.UPDATE, committee, "Evaluation committee criteria saved.")
        return Response(_overview(committee))


class CommitteeAssignmentCreateView(APIView):
    permission_classes = [CanAccessProcurement]

    @extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request, pk):
        committee, error = _committee(pk, create=True)
        if error:
            return error
        email, name = str(request.data.get("email", "")).strip().lower(), str(request.data.get("full_name", "")).strip()
        if not name or "@" not in email:
            return _error("invalid_member", "A valid member name and email are required.")
        solicitation = committee.solicitation
        if (solicitation.invitations.filter(email__iexact=email).exists() or
                SupplierAccount.objects.filter(user__email__iexact=email, supplier__solicitation_invitations__solicitation=solicitation).exists()):
            return _error("supplier_conflict", "A supplier account associated with an invited supplier cannot evaluate this solicitation.", 409)
        if email in {user_email.lower() for user_email in [solicitation.requisition.requester.email, *solicitation.request_links.values_list("requisition__requester__email", flat=True)] if user_email}:
            return _error("requester_conflict", "The requester cannot evaluate this solicitation.", 409)
        if solicitation.requisition.requester_id == request.user.pk or solicitation.request_links.filter(requisition__requester=request.user).exists():
            return _error("requester_conflict", "The requester cannot assign evaluators.", 403)
        if solicitation.requisition.coi_declarations.filter(declared_by=request.user).exclude(status="none").exists():
            return _error("officer_conflict", "A recused officer cannot assign evaluators.", 403)
        if solicitation.bid_evaluations.exists() or CommitteeRecommendation.objects.filter(committee=committee).exists():
            return _error("committee_closed", "Results already sent to the CFO.", 409)
        if not committee.criteria.exists():
            return _error("criteria_required", "Set evaluation criteria before inviting committee members.", 409)
        if committee.assignments.filter(member__email__iexact=email).exists():
            return _error("member_exists", "This member is already assigned to the committee.", 409)
        member, _ = EvaluationCommitteeMember.objects.get_or_create(email=email, defaults={"full_name": name})
        if not member.is_active:
            return _error("member_inactive", "This committee member is inactive.", 409)
        if not committee.deadline:
            committee.deadline = solicitation.closing_at + timedelta(days=7)
            committee.save(update_fields=["deadline"])
        assignment = CommitteeAssignment.objects.create(
            committee=committee, member=member, invited_by=request.user,
            link_expires_at=committee.deadline + timedelta(days=7),
        )
        _send_invite(assignment, request)
        return Response(_overview(committee), status=201)


class CommitteeAssignmentActionView(APIView):
    permission_classes = [CanAccessProcurement]
    serializer_class = CommitteeResponseSchemaSerializer

    @extend_schema(responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request, pk, aid, action):
        committee, error = _committee(pk)
        if error:
            return error
        assignment = committee.assignments.filter(pk=aid).first()
        if not assignment:
            return _error("not_found", "Committee assignment not found.", 404)
        if action == "resend":
            if assignment.status in ("SUBMITTED", "RECUSED", "REVOKED"):
                return _error("assignment_closed", "This assignment cannot be resent.", 409)
            _send_invite(assignment, request, resend=True)
        else:
            if assignment.status in ("SUBMITTED", "RECUSED", "REVOKED"):
                return _error("assignment_closed", "This assignment can no longer be revoked.", 409)
            assignment.status = CommitteeAssignment.Status.REVOKED
            assignment.save(update_fields=["status"])
            EvaluationAccessToken.objects.filter(assignment=assignment, revoked_at__isnull=True).update(revoked_at=timezone.now())
            _audit(request, AuditLog.Action.UPDATE, assignment, "Committee assignment revoked.")
            _forward_results(committee, request)
        return Response(_overview(committee))


class CommitteeRecommendationView(APIView):
    permission_classes = [CanAccessProcurement]

    @extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request, pk):
        committee, error = _committee(pk)
        if error:
            return error
        # Compatibility for committees completed before automatic routing.
        if not _forward_results(committee, request):
            return _error("committee_incomplete", "Only completed, unrecorded results can be forwarded.", 409)
        return Response(_overview(committee))


def _forward_results(committee, request):
    """Forward all submitted votes unchanged. A split vote has no endorsed supplier."""
    from requisitions.evaluation_routes import notify_evaluation

    committee = EvaluationCommittee.objects.select_for_update().get(pk=committee.pk)
    if _status(committee) != "COMPLETE":
        return False
    submitted = list(committee.assignments.filter(status="SUBMITTED").select_related(
        "member", "recommendation", "invited_by").order_by("pk"))
    rows = _consolidated(committee)
    suppliers = {row["quote"]: row["supplier_name"] for row in rows}
    votes = {(a.recommendation.decision, a.recommendation.quote_id) for a in submitted}
    decision, quote_id = next(iter(votes)) if len(votes) == 1 else ("review", None)
    coordinator = submitted[0].invited_by or committee.solicitation.created_by
    summary = "Committee members agreed." if len(votes) == 1 else "Members differed. No single supplier was endorsed."
    lines = [summary]
    for member in submitted:
        vote = member.recommendation
        lines.append(f"{member.member.full_name}: {vote.get_decision_display()} {suppliers.get(vote.quote_id, '')} - {vote.justification}")
    lines.extend(f"{row['supplier_name']}: {row['weighted_total']}/100" for row in rows)
    bid = BidEvaluation.objects.create(
        solicitation=committee.solicitation, requisition=committee.solicitation.requisition,
        evaluated_by=coordinator, criteria="Evaluation committee",
        score=next((row["weighted_total"] for row in rows if row["quote"] == quote_id), 0),
        recommended_quote_id=quote_id, source=BidEvaluation.Source.COMMITTEE, member_count=len(submitted),
        recommendation=decision, notes="\n".join(lines),
    )
    CommitteeRecommendation.objects.create(committee=committee, decision=decision, quote_id=quote_id,
        justification=summary, recorded_by=coordinator, bid_evaluation=bid)
    notify_evaluation(bid)
    _audit(request, AuditLog.Action.CREATE, bid, "Committee results forwarded to the CFO.")
    return True


class CommitteeMemberView(APIView):
    authentication_classes = []
    permission_classes = [IsNotSupplierOrStoreManager]

    @extend_schema(responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def get(self, request, token):
        record, error = _resolve_token(token)
        if error:
            return error
        assignment = record.assignment
        if assignment.status == "INVITED":
            assignment.status = CommitteeAssignment.Status.OPENED
            assignment.save(update_fields=["status"])
        committee = EvaluationCommittee.objects.select_for_update().get(pk=assignment.committee_id)
        if committee.criteria_locked_at is None:
            committee.criteria_locked_at = timezone.now()
            committee.save(update_fields=["criteria_locked_at"])
            _audit(request, AuditLog.Action.UPDATE, committee, "Evaluation criteria locked when a member opened their link.")
        _audit(request, AuditLog.Action.VIEW, assignment, "Committee evaluation link opened.")
        return Response(_member_payload(assignment))

    @extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request, token):
        """Member declaration endpoint; other member writes dispatch by subpath."""
        record, error = _resolve_token(token)
        if error:
            return error
        assignment = record.assignment
        if assignment.status in ("SUBMITTED", "RECUSED", "REVOKED"):
            return _error("assignment_closed", "This assignment is closed to changes.", 409)
        value = request.data.get("status")
        if value not in ("none", "recused"):
            return _error("invalid_declaration", "Declaration status must be none or recused.")
        declaration, _ = CommitteeDeclaration.objects.get_or_create(assignment=assignment)
        if declaration.declared_at:
            return _error("declaration_locked", "The declaration has already been recorded.", 409)
        declaration.status = value
        declaration.details = str(request.data.get("details", ""))
        declaration.declared_at = timezone.now()
        declaration.save()
        if value == "recused":
            assignment.status = CommitteeAssignment.Status.RECUSED
            assignment.save(update_fields=["status"])
            _notify_procurement(NotificationEvent.COMMITTEE_RECUSAL, "Committee member recused",
                                f"{assignment.member.full_name} recused from {assignment.committee.solicitation.reference}.", assignment.committee)
            _forward_results(assignment.committee, request)
        elif assignment.status == "OPENED":
            assignment.status = CommitteeAssignment.Status.IN_PROGRESS
            assignment.save(update_fields=["status"])
        _audit(request, AuditLog.Action.CREATE, declaration, "Committee conflict declaration recorded.")
        return Response(_member_payload(assignment))


class CommitteeMemberScoresView(APIView):
    authentication_classes = []
    permission_classes = [IsNotSupplierOrStoreManager]

    @extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def put(self, request, token):
        record, error = _resolve_token(token)
        if error:
            return error
        assignment = record.assignment
        declaration = CommitteeDeclaration.objects.filter(assignment=assignment).first()
        if not declaration or not declaration.declared_at or declaration.status != "none":
            return _error("declaration_required", "Declare no conflict before scoring bids.", 409)
        if assignment.status in ("SUBMITTED", "RECUSED", "REVOKED") or record.is_used:
            return _error("assignment_closed", "Scores are locked for this assignment.", 409)
        quotes = {q.pk: q for q in _quotes(assignment.committee)}
        criteria = {c.pk: c for c in assignment.committee.criteria.all()}
        rows = request.data.get("scores", [])
        if not isinstance(rows, list):
            return _error("invalid_scores", "Scores must be a list.")
        for row in rows:
            try:
                quote, criterion = quotes[int(row["quote"])], criteria[int(row["criterion"])]
                score = Decimal(str(row["score"]))
                if not Decimal("0") <= score <= Decimal("100"):
                    raise ValueError
            except (KeyError, TypeError, ValueError, ArithmeticError):
                return _error("invalid_score", "Each score must reference a quote and criterion in this solicitation and be between 0 and 100.")
        for row in rows:
            obj, _ = CommitteeScore.objects.update_or_create(
                assignment=assignment, quote_id=int(row["quote"]), criterion_id=int(row["criterion"]),
                defaults={"score": Decimal(str(row["score"])), "comment": str(row.get("comment", ""))},
            )
            _audit(request, AuditLog.Action.UPDATE, obj, "Committee evaluation score saved.")
        if assignment.status == "OPENED":
            assignment.status = CommitteeAssignment.Status.IN_PROGRESS
            assignment.save(update_fields=["status"])
        return Response(_member_payload(assignment))


class CommitteeMemberSubmitView(APIView):
    authentication_classes = []
    permission_classes = [IsNotSupplierOrStoreManager]

    @extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request, token):
        record, error = _resolve_token(token)
        if error:
            return error
        assignment = record.assignment
        if assignment.status == "SUBMITTED":
            return _error("already_submitted", "This evaluation has already been submitted.", 409)
        declaration = CommitteeDeclaration.objects.filter(assignment=assignment).first()
        if not declaration or not declaration.declared_at or declaration.status != "none":
            return _error("declaration_required", "Declare no conflict before submitting scores.", 409)
        if assignment.status in ("RECUSED", "REVOKED"):
            return _error("assignment_closed", "This assignment is closed.", 409)
        committee = assignment.committee
        quotes, criteria = _quotes(committee), list(committee.criteria.all())
        if not quotes or not criteria or assignment.scores.count() != len(quotes) * len(criteria):
            return _error("scores_incomplete", "Score every criterion for every quote before submission.", 409)
        for quote in quotes:
            present = set(assignment.scores.filter(quote=quote).values_list("criterion_id", flat=True))
            if present != {c.pk for c in criteria}:
                return _error("scores_incomplete", "Score every criterion for every quote before submission.", 409)
        # UAT 22 Dec: quality is judged by people, who justify each technical score.
        if assignment.scores.filter(criterion__section=EvaluationCriterion.Section.TECHNICAL, comment__regex=r"^\s*$").exists():
            return _error("justification_required", "Justify every technical (quality) score with a comment before submission.", 409)
        decision = request.data.get("recommendation", {})
        choice = decision.get("decision")
        quote_id = decision.get("quote")
        quote = next((q for q in quotes if q.pk == quote_id), None) if quote_id else None
        justification = str(decision.get("justification", "")).strip()
        if choice not in ("award", "reject", "rebid") or (choice == "award" and quote is None):
            return _error("invalid_recommendation", "Choose a valid decision and, for award, a quote from this solicitation.")
        CommitteeMemberRecommendation.objects.update_or_create(
            assignment=assignment, defaults={"decision": choice, "quote": quote if choice == "award" else None,
                                             "justification": justification},
        )
        assignment.status = CommitteeAssignment.Status.SUBMITTED
        assignment.submitted_at = timezone.now()
        assignment.save(update_fields=["status", "submitted_at"])
        record.is_used = True
        record.save(update_fields=["is_used"])
        _audit(request, AuditLog.Action.UPDATE, assignment, "Committee evaluation submitted.")
        _notify_procurement(NotificationEvent.COMMITTEE_SUBMITTED, "Committee evaluation submitted",
                            f"{assignment.member.full_name} submitted an evaluation for {committee.solicitation.reference}.", committee)
        if _forward_results(committee, request):
            _notify_procurement(NotificationEvent.COMMITTEE_COMPLETE, "Evaluation committee complete",
                                f"The committee for {committee.solicitation.reference} has completed evaluation.", committee)
        return Response(_member_payload(assignment))

