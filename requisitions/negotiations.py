from decimal import Decimal

from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import AuditorReadOnly, CanAccessProcurement, IsActiveSupplier
from .models import Award, BidEvaluation, SupplierQuote, SupplierQuoteNegotiation
from .serializers import SupplierQuoteNegotiationInputSerializer, SupplierQuoteNegotiationSerializer
from .sourcing import ensure_responses_reviewable


def _pending_offer(quote):
    last = quote.negotiations.order_by("-created_at", "-pk").first()
    return last if last and last.action == SupplierQuoteNegotiation.Action.OFFER else None


def ensure_quote_negotiations_resolved(requisition_id):
    quotes = SupplierQuote.objects.filter(invitation__solicitation__requisition_id=requisition_id).prefetch_related("negotiations")
    for quote in quotes:
        pending = _pending_offer(quote)
        if pending:
            raise ValidationError({"negotiation": f"Resolve the open price offer for {quote.reference} before evaluation starts."})


def _validate_offer(quote, data):
    amount = data.get("amount")
    lines = data.get("lines")
    quote_lines = list(quote.lines.all())
    if quote_lines and not lines:
        raise ValidationError({"lines": "Provide revised prices for each quoted line."})
    if lines:
        current = {line.line_key: line.quantity for line in quote_lines}
        supplied = {line["line_key"]: line["quantity"] for line in lines}
        if len(supplied) != len(lines) or supplied != current:
            raise ValidationError({"lines": "Negotiated prices must match every original quotation line and quantity."})
        total = sum((Decimal(line["unit_price"]) * line["quantity"] for line in lines), Decimal("0.00"))
        if amount is not None and Decimal(amount) != total:
            raise ValidationError({"amount": "The offer amount must equal the total of its line prices."})
        amount = total
    if amount is None:
        raise ValidationError({"amount": "Provide an offer amount."})
    if not (data.get("message") or "").strip():
        raise ValidationError({"message": "Add a note explaining the offer or counter-offer."})
    return amount, lines


@transaction.atomic
def _record_negotiation(*, quote, actor, user, data, request):
    quote = SupplierQuote.objects.select_for_update().select_related("invitation__solicitation", "invitation__supplier").get(pk=quote.pk)
    solicitation = quote.invitation.solicitation
    ensure_responses_reviewable(solicitation)
    if quote.status != SupplierQuote.Status.SUBMITTED:
        raise ValidationError("Negotiation is available before evaluation and award only.")
    if BidEvaluation.objects.filter(requisition_id=solicitation.requisition_id).exists() or Award.objects.filter(solicitation=solicitation).exists():
        raise ValidationError("Negotiation has closed because evaluation has started.")

    action = data["action"]
    pending = _pending_offer(quote)
    if quote.original_amount is None:
        quote.original_amount = quote.amount
        quote.original_lines = [
            {"line_key": line.line_key, "quantity": line.quantity, "unit_price": str(line.unit_price), "line_total": str(line.line_total)}
            for line in quote.lines.all()
        ]
        quote.save(update_fields=["original_amount", "original_lines"])
    if action == SupplierQuoteNegotiation.Action.OFFER:
        if actor == SupplierQuoteNegotiation.Actor.SUPPLIER and not pending:
            raise ValidationError("The Procurement Officer must start the negotiation. You can respond to or counter their offer.")
        if quote.negotiations.filter(action=SupplierQuoteNegotiation.Action.ACCEPTED).exists():
            raise ValidationError("The negotiated price has been accepted; continue to evaluation.")
        if pending and pending.actor == actor:
            raise ValidationError("Wait for the other party to respond, or respond to their offer first.")
        amount, lines = _validate_offer(quote, data)
        event = SupplierQuoteNegotiation.objects.create(
            quote=quote, actor=actor, action=action, amount=amount,
            lines=[{"line_key": line["line_key"], "quantity": line["quantity"], "unit_price": str(line["unit_price"]),
                    "line_total": str(Decimal(line["unit_price"]) * line["quantity"])} for line in lines] if lines else None,
            message=data["message"].strip(), created_by=user,
        )
    else:
        if not pending:
            raise ValidationError("There is no open offer to accept or decline.")
        if pending.actor == actor:
            raise ValidationError("You cannot respond to your own offer.")
        fallback = "Offer accepted." if action == SupplierQuoteNegotiation.Action.ACCEPTED else "Offer declined."
        message = (data.get("message") or "").strip() or fallback
        event = SupplierQuoteNegotiation.objects.create(
            quote=quote, actor=actor, action=action, message=message, created_by=user,
        )
        if action == SupplierQuoteNegotiation.Action.ACCEPTED:
            quote.amount = pending.amount
            quote.save(update_fields=["amount"])
            if pending.lines:
                for line in pending.lines:
                    quote.lines.filter(line_key=line["line_key"]).update(unit_price=line["unit_price"], line_total=line["line_total"])

    record_audit(
        action=AuditLog.Action.UPDATE, module="requisitions", request=request, instance=quote,
        details=f"{actor.lower().capitalize()} {action.lower()} quotation negotiation {event.pk}.",
    )
    return event


class ProcurementQuoteNegotiationView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurement, AuditorReadOnly]

    def get_quote(self, pk):
        return get_object_or_404(SupplierQuote.objects.select_related("invitation__solicitation", "invitation__supplier").prefetch_related("lines", "negotiations__created_by"), pk=pk)

    @extend_schema(tags=["RFQ / RFP"], summary="List negotiation history for a supplier quote", responses={200: SupplierQuoteNegotiationSerializer(many=True)})
    def get(self, request, pk):
        quote = self.get_quote(pk)
        ensure_responses_reviewable(quote.invitation.solicitation)
        return Response(SupplierQuoteNegotiationSerializer(quote.negotiations.select_related("created_by"), many=True).data)

    @extend_schema(tags=["RFQ / RFP"], summary="Make or respond to a supplier price offer", request=SupplierQuoteNegotiationInputSerializer, responses={201: SupplierQuoteNegotiationSerializer})
    def post(self, request, pk):
        quote = self.get_quote(pk)
        serializer = SupplierQuoteNegotiationInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        event = _record_negotiation(quote=quote, actor=SupplierQuoteNegotiation.Actor.PROCUREMENT,
                                    user=request.user, data=serializer.validated_data, request=request)
        return Response(SupplierQuoteNegotiationSerializer(event).data, status=status.HTTP_201_CREATED)


class SupplierQuoteNegotiationView(APIView):
    permission_classes = [IsActiveSupplier]

    def get_quote(self, request, pk):
        return get_object_or_404(SupplierQuote.objects.select_related("invitation__solicitation", "invitation__supplier").prefetch_related("lines", "negotiations__created_by"), pk=pk, invitation__supplier=request.supplier)

    @extend_schema(tags=["SUPPLIER QUOTES"], summary="View negotiation history for your quotation", responses={200: SupplierQuoteNegotiationSerializer(many=True)})
    def get(self, request, pk):
        quote = self.get_quote(request, pk)
        ensure_responses_reviewable(quote.invitation.solicitation)
        return Response(SupplierQuoteNegotiationSerializer(quote.negotiations.select_related("created_by"), many=True).data)

    @extend_schema(tags=["SUPPLIER QUOTES"], summary="Counter or respond to a procurement price offer", request=SupplierQuoteNegotiationInputSerializer, responses={201: SupplierQuoteNegotiationSerializer})
    def post(self, request, pk):
        quote = self.get_quote(request, pk)
        serializer = SupplierQuoteNegotiationInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        event = _record_negotiation(quote=quote, actor=SupplierQuoteNegotiation.Actor.SUPPLIER,
                                    user=request.user, data=serializer.validated_data, request=request)
        return Response(SupplierQuoteNegotiationSerializer(event).data, status=status.HTTP_201_CREATED)
