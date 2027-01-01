"""UAT 22 Dec (sections 6 and 8): awards above the approved amount.

Tobias quoted UGX 180,000 against a lower estimate. His quote was accepted,
but the contract was refused as "exceeds the approved requisition amount".
An award above the approved amount now waits for Finance to approve the
higher amount; after that the order or contract is checked against it.
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone

from shared_auth.grants import FINANCE_REVIEW_PERMISSION, has_pms_permission

from .models import Award, BidEvaluation, PurchaseOrder, SupplierQuote, SupplierQuoteLine
from .tests import RequisitionTestBase, SolicitationSetup, make_user


class AwardBudgetRevisionTests(SolicitationSetup, RequisitionTestBase):
    def setUp(self):
        super().setUp()
        # Two items at UGX 100 each: UGX 200 approved.
        self.cfo = make_user("award-cfo")
        self.cfo.groups.add(Group.objects.get_or_create(name="CFO")[0])
        self.finance = make_user("award-finance")
        self.finance.groups.add(Group.objects.get_or_create(name="Finance")[0])
        self.assertTrue(has_pms_permission(self.finance, FINANCE_REVIEW_PERMISSION))
        self.solicitation = self.published()
        self.solicitation.closing_at = timezone.now() - timedelta(days=1)
        self.solicitation.published_at = timezone.now() - timedelta(days=2)
        self.solicitation.save(update_fields=["closing_at", "published_at"])
        BidEvaluation.objects.create(
            requisition=self.requisition, evaluated_by=self.officer,
            criteria="Quality and price", score="90", recommendation="award",
        )

    def quote(self, unit_price):
        item = self.requisition.items.get()
        total = Decimal(unit_price) * item.quantity
        quote = SupplierQuote.objects.create(
            invitation=self.solicitation.invitations.first(), amount=total, response="Offer", reference="QUO-WIN",
        )
        SupplierQuoteLine.objects.create(
            quote=quote, line_key="item-1", quantity=item.quantity, unit_price=unit_price, line_total=total,
        )
        return quote

    def award(self, quote):
        self.client.force_authenticate(self.cfo)
        response = self.client.post(
            reverse("solicitation-award-list", args=[self.solicitation.pk]),
            {"winning_quote": quote.pk, "justification": "Best quality"}, format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def finalize(self, award):
        self.client.force_authenticate(self.cfo)
        return self.client.post(
            reverse("solicitation-award-finalize", args=[self.solicitation.pk, award["id"]]), {}, format="json")

    def decide(self, award, decision, note="", user=None):
        self.client.force_authenticate(user or self.finance)
        return self.client.post(
            reverse("solicitation-award-budget-revision", args=[self.solicitation.pk, award["id"]]),
            {"decision": decision, "note": note}, format="json",
        )

    def order(self, quote, unit_price):
        self.client.force_authenticate(self.officer)
        item = self.requisition.items.get()
        return self.client.post(reverse("requisition-purchase-order-generate", args=[self.requisition.pk]), {
            "supplier": quote.invitation.supplier_id, "quote": quote.pk,
            "delivery_address": "School store", "terms": "As quoted",
            "line_prices": [{"requisition_item": item.pk, "unit_price": unit_price}],
        }, format="json")

    def test_award_within_the_approved_amount_needs_no_finance_step(self):
        award = self.award(self.quote("90.00"))
        self.assertEqual(award["budget_revision_status"], "NOT_REQUIRED")
        self.assertEqual(self.finalize(award).status_code, 200)

    def test_award_above_the_approved_amount_waits_for_finance_then_orders_at_the_award_price(self):
        quote = self.quote("150.00")
        award = self.award(quote)
        self.assertEqual(award["budget_revision_status"], "PENDING")
        self.assertEqual(Decimal(award["budget_revision_amount"]), Decimal("300.00"))
        self.assertEqual(self.finalize(award).status_code, 409)

        self.client.force_authenticate(self.finance)
        queue = self.client.get(reverse("award-budget-revision-queue"))
        self.assertEqual([row["id"] for row in queue.data], [award["id"]])

        approved = self.decide(award, "approve", "Budget revised for the better quality offer.")
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data["budget_revision_status"], "APPROVED")
        self.assertEqual(self.finalize(award).status_code, 200)

        Award.objects.filter(pk=award["id"]).update(status=Award.Status.FINALIZED)
        SupplierQuote.objects.filter(pk=quote.pk).update(status=SupplierQuote.Status.AWARDED)
        created = self.order(quote, "150.00")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(PurchaseOrder.objects.get(pk=created.data["id"]).total, Decimal("300.00"))

    def test_finance_can_reject_the_higher_amount_with_a_reason(self):
        award = self.award(self.quote("150.00"))
        self.assertEqual(self.decide(award, "reject").status_code, 400)
        rejected = self.decide(award, "reject", "No budget left this term.")
        self.assertEqual(rejected.data["budget_revision_status"], "REJECTED")
        self.assertEqual(self.finalize(award).status_code, 409)

    def test_only_finance_decides_the_higher_amount(self):
        award = self.award(self.quote("150.00"))
        self.assertEqual(self.decide(award, "approve", user=self.officer).status_code, 403)


from django.core import mail
from django.test import override_settings


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class SplitCommitteeAwardTests(AwardBudgetRevisionTests):
    """A split committee leaves the choice to the CFO; the finalized award still leads to the order."""

    def setUp(self):
        super().setUp()
        BidEvaluation.objects.filter(requisition=self.requisition).update(recommendation="review")

    def test_cfo_award_after_a_split_committee_opens_the_purchase_order_step(self):
        quote = self.quote("90.00")
        award = self.award(quote)
        self.assertEqual(self.finalize(award).status_code, 200)
        self.client.force_authenticate(self.officer)
        detail = self.client.get(reverse("requisition-detail", args=[self.requisition.pk]))
        self.assertEqual(detail.data["purchase_order_award"]["award_id"], award["id"])
        self.assertEqual(self.order(quote, "90.00").status_code, 201)

    def test_a_rebid_recommendation_still_has_no_order(self):
        quote = self.quote("90.00")
        award = self.award(quote)
        self.assertEqual(self.finalize(award).status_code, 200)
        BidEvaluation.objects.filter(requisition=self.requisition).update(recommendation="rebid")
        self.client.force_authenticate(self.officer)
        detail = self.client.get(reverse("requisition-detail", args=[self.requisition.pk]))
        self.assertIsNone(detail.data["purchase_order_award"])

    test_award_within_the_approved_amount_needs_no_finance_step = None
    test_award_above_the_approved_amount_waits_for_finance_then_orders_at_the_award_price = None
    test_finance_can_reject_the_higher_amount_with_a_reason = None
    test_only_finance_decides_the_higher_amount = None


class AwardOutcomeEmailTests(AwardBudgetRevisionTests):
    """UAT 22 Dec: award and unsuccessful-bid emails reach the suppliers."""

    def test_finalizing_an_award_emails_the_winner_and_the_others(self):
        winner = self.quote("90.00")
        other = SupplierQuote.objects.create(invitation=self.solicitation.invitations.last(), amount="190.00", response="Offer", reference="QUO-OTHER")
        award = self.award(winner)
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.finalize(award).status_code, 200)
        subjects = {message.to[0]: message.subject for message in mail.outbox}
        self.assertIn("successful", subjects[winner.invitation.email])
        self.assertIn("outcome", subjects[other.invitation.email])

    test_award_within_the_approved_amount_needs_no_finance_step = None
    test_award_above_the_approved_amount_waits_for_finance_then_orders_at_the_award_price = None
    test_finance_can_reject_the_higher_amount_with_a_reason = None
    test_only_finance_decides_the_higher_amount = None


class AwardNextDocumentTests(AwardBudgetRevisionTests):
    """UAT 22 Dec: one post-award stage, a purchase order or a contract."""

    def finalize_with(self, award, document):
        self.client.force_authenticate(self.cfo)
        return self.client.post(reverse("solicitation-award-finalize", args=[self.solicitation.pk, award["id"]]),
                                {"next_document": document}, format="json")

    def test_goods_go_on_a_purchase_order(self):
        award = self.award(self.quote("90.00"))
        self.assertEqual(award["next_document"], "PURCHASE_ORDER")
        self.assertEqual(self.finalize_with(award, "INVALID").status_code, 400)
        self.assertEqual(self.finalize_with(award, "PURCHASE_ORDER").data["next_document"], "PURCHASE_ORDER")

    def test_goods_can_be_awarded_to_a_contract(self):
        from .serializers import RequisitionSerializer
        quote = self.quote("90.00")
        award = self.award(quote)
        self.assertEqual(self.finalize_with(award, "CONTRACT").data["next_document"], "CONTRACT")
        SupplierQuote.objects.filter(pk=quote.pk).update(status=SupplierQuote.Status.AWARDED)
        self.requisition.refresh_from_db()
        data = RequisitionSerializer(self.requisition).data
        self.assertIsNone(data["purchase_order_award"])
        self.assertEqual(data["contract_award"]["next_document"], "CONTRACT")
        url = reverse("contract-generate", args=[self.requisition.pk])
        self.client.force_authenticate(self.officer)
        draft = self.client.get(url)
        self.assertEqual(draft.status_code, 200, getattr(draft, "data", None))
        self.assertTrue(draft.content.startswith(b"PK"))
        created = self.client.post(url, {
            "title": "Goods agreement", "start_date": "2027-01-01", "end_date": "2027-02-01",
            "description": "Delivery to the school", "obligations": "Supply the awarded items",
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["kind"], "GOODS")
        self.assertEqual(self.order(quote, "90.00").status_code, 400)

    def test_a_mixed_request_chosen_for_a_contract_gets_no_purchase_order(self):
        from .models import Requisition
        Requisition.objects.filter(pk=self.requisition.pk).update(request_type="mixed")
        quote = self.quote("90.00")
        award = self.award(quote)
        self.assertEqual(award["next_document"], "BOTH")
        self.assertEqual(self.finalize_with(award, "CONTRACT").data["next_document"], "CONTRACT")
        SupplierQuote.objects.filter(pk=quote.pk).update(status=SupplierQuote.Status.AWARDED)
        refused = self.order(quote, "90.00")
        self.assertEqual(refused.status_code, 400)
        self.assertIn("contract", str(refused.data))

    test_award_within_the_approved_amount_needs_no_finance_step = None
    test_award_above_the_approved_amount_waits_for_finance_then_orders_at_the_award_price = None
    test_finance_can_reject_the_higher_amount_with_a_reason = None
    test_only_finance_decides_the_higher_amount = None
