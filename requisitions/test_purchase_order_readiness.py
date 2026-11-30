from datetime import timedelta

from django.utils import timezone
from django.urls import reverse

from .models import Award, BidEvaluation, SupplierQuote
from .serializers import RequisitionSerializer
from .tests import RequisitionTestBase, SolicitationSetup


class PurchaseOrderReadinessTests(SolicitationSetup, RequisitionTestBase):
    def test_only_finalized_award_on_closed_sourcing_is_ready(self):
        solicitation = self.published()
        invitation = solicitation.invitations.first()
        quote = SupplierQuote.objects.create(invitation=invitation, amount="20.00", response="Offer")
        evaluation = BidEvaluation.objects.create(requisition=self.requisition, evaluated_by=self.officer,
                                                  criteria="Price", score="90", recommendation="award")
        award = Award.objects.create(solicitation=solicitation, requisition=self.requisition,
                                     winning_quote=quote, bid_evaluation=evaluation,
                                     awarded_by=self.officer, justification="Best offer", reference="AWARD-TEST")

        def readiness():
            return RequisitionSerializer(self.requisition).data["purchase_order_award"]

        self.assertIsNone(readiness())
        solicitation.published_at = timezone.now() - timedelta(days=2)
        solicitation.closing_at = timezone.now() - timedelta(days=1)
        solicitation.save(update_fields=["published_at", "closing_at"])
        self.assertIsNone(readiness())
        award.status = Award.Status.FINALIZED
        award.finalized_at = timezone.now()
        award.save(update_fields=["status", "finalized_at"])
        self.assertIsNone(readiness())
        quote.status = SupplierQuote.Status.AWARDED
        quote.save(update_fields=["status"])
        self.assertEqual(readiness(), {"solicitation_id": solicitation.pk, "winning_quote_id": quote.pk})
        response = self.client.post(reverse("requisition-purchase-order-generate", args=[self.requisition.pk]), {
            "supplier": invitation.supplier_id, "quote": quote.pk,
            "delivery_address": "School", "terms": "As agreed",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.requisition.refresh_from_db()
        self.assertIsNone(readiness())
