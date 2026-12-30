from datetime import timedelta

from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone

from .models import BidEvaluation, ConflictOfInterestDeclaration, Solicitation, SupplierQuote
from .tests import RequisitionTestBase, SolicitationSetup, make_user


class EvaluationRouteTests(SolicitationSetup, RequisitionTestBase):
    def response(self, kind):
        draft = self.draft(kind=kind)
        suppliers = self.suppliers[:1] if kind == "DIRECT" else self.suppliers
        published = self.publish(draft.data["id"], [s.pk for s in suppliers])
        self.assertEqual(published.status_code, 200, published.data)
        self.document = Solicitation.objects.get(pk=draft.data["id"])
        self.quote = SupplierQuote.objects.create(invitation=self.document.invitations.first(), amount="20.00", response="Offer")
        self.payload = {"requisition": self.requisition.pk, "solicitation": self.document.pk,
                        "criteria": "Price", "score": 90, "recommendation": "award"}

    def declare(self):
        ConflictOfInterestDeclaration.objects.create(requisition=self.requisition, declared_by=self.officer, status="none")

    def test_direct_skips_scoring_and_reaches_purchase_order(self):
        self.response("DIRECT")
        self.assertEqual(self.document.effective_status, "CLOSED")
        self.assertEqual(self.client.get(reverse("solicitation-quotes", args=[self.document.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("solicitation-committee", args=[self.document.pk])).status_code, 409)
        url = reverse("solicitation-award-list", args=[self.document.pk])
        body = {"winning_quote": self.quote.pk, "justification": "Supplier meets requirements"}
        self.assertEqual(self.client.post(url, body, format="json").status_code, 403)
        self.declare()
        self.assertEqual(self.client.post("/api/procurement/bid-evaluations/", self.payload, format="json").status_code, 400)
        draft = self.client.post(url, body, format="json")
        self.assertEqual(draft.status_code, 201, draft.data)
        self.assertFalse(BidEvaluation.objects.exists())
        finalized = self.client.post(reverse("solicitation-award-finalize", args=[self.document.pk, draft.data["id"]]),
                                     {"next_document": "PURCHASE_ORDER"}, format="json")
        self.assertEqual(finalized.status_code, 200, finalized.data)
        created = self.client.post(reverse("requisition-purchase-order-generate", args=[self.requisition.pk]), {
            "supplier": self.quote.invitation.supplier_id, "quote": self.quote.pk,
            "line_prices": [{"requisition_item": self.requisition.items.get().pk, "unit_price": "10.00"}],
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)

    def test_direct_can_choose_contract_without_bid_evaluation(self):
        from .serializers import RequisitionSerializer

        self.response("DIRECT")
        self.declare()
        draft = self.client.post(reverse("solicitation-award-list", args=[self.document.pk]),
                                 {"winning_quote": self.quote.pk, "justification": "Agreed scope"}, format="json")
        finalized = self.client.post(reverse("solicitation-award-finalize", args=[self.document.pk, draft.data["id"]]),
                                     {"next_document": "CONTRACT"}, format="json")
        self.assertEqual(finalized.status_code, 200, finalized.data)
        result = RequisitionSerializer(self.requisition).data
        self.assertEqual(result["contract_award"]["winning_quote_id"], self.quote.pk)
        self.assertIsNone(result["purchase_order_award"])

    def test_competitive_response_requires_opening_and_independent_declaration(self):
        self.response("RFQ")
        url = "/api/procurement/bid-evaluations/"
        self.assertEqual(self.client.post(url, self.payload, format="json").status_code, 403)
        Solicitation.objects.filter(pk=self.document.pk).update(
            published_at=timezone.now()-timedelta(days=2), closing_at=timezone.now()-timedelta(days=1))
        self.assertEqual(self.client.post(url, self.payload, format="json").status_code, 403)
        self.declare()
        saved = self.client.post(url, self.payload, format="json")
        self.assertEqual(saved.status_code, 201, saved.data)
        self.assertEqual(saved.data["solicitation"], self.document.pk)

    def test_competitive_award_requires_independent_cfo_at_both_steps(self):
        self.response("RFQ")
        Solicitation.objects.filter(pk=self.document.pk).update(
            published_at=timezone.now()-timedelta(days=2), closing_at=timezone.now()-timedelta(days=1))
        self.declare()
        cfo = make_user("independent-cfo")
        cfo.groups.add(Group.objects.get_or_create(name="CFO")[0])
        evaluation = self.client.post("/api/procurement/bid-evaluations/",
            {**self.payload, "recommended_quote": self.quote.pk}, format="json")
        self.assertEqual(evaluation.status_code, 201, evaluation.data)
        self.assertEqual(evaluation.data["recommended_quote"], self.quote.pk)
        url = reverse("solicitation-award-list", args=[self.document.pk])
        body = {"winning_quote": self.quote.pk, "bid_evaluation": evaluation.data["id"], "justification": "Best offer"}
        self.assertEqual(self.client.post(url, body, format="json").status_code, 403)
        from notifications.models import Notification
        self.assertTrue(Notification.objects.filter(recipient=cfo, title="Supplier recommendation awaiting CFO award").exists())
        self.client.force_authenticate(cfo)
        self.assertEqual(self.client.get("/api/procurement/bid-evaluations/").status_code, 200)
        self.assertEqual(self.client.get(reverse("solicitation-quotes", args=[self.document.pk])).status_code, 200)
        draft = self.client.post(url, body, format="json")
        self.assertEqual(draft.status_code, 201, draft.data)
        finalize = reverse("solicitation-award-finalize", args=[self.document.pk, draft.data["id"]])
        self.client.force_authenticate(self.officer)
        self.assertEqual(self.client.post(finalize).status_code, 403)
        self.client.force_authenticate(cfo)
        ConflictOfInterestDeclaration.objects.create(requisition=self.requisition, declared_by=cfo, status="recused")
        self.assertEqual(self.client.post(finalize).status_code, 403)
