from datetime import timedelta

from django.utils import timezone

from .tests import RequisitionTestBase, SolicitationSetup


class PublicTenderPublishingTests(SolicitationSetup, RequisitionTestBase):
    def test_open_tender_can_publish_without_registered_suppliers(self):
        from suppliers.models import Supplier
        Supplier.objects.update(status=Supplier.Status.PENDING)
        draft = self.draft(kind="OPEN_TENDER", opening_at=(timezone.now() + timedelta(days=8)).isoformat())
        self.assertEqual(draft.status_code, 201, draft.data)
        published = self.publish(draft.data["id"], [])
        self.assertEqual(published.status_code, 200, published.data)
        self.assertIn("supplierOnboarding=", published.data["public_link"])
        self.assertEqual(published.data["invitations"], [])

    def test_private_rfq_still_requires_suppliers(self):
        draft = self.draft()
        self.assertEqual(draft.status_code, 201, draft.data)
        self.assertEqual(self.publish(draft.data["id"], []).status_code, 400)

    def test_direct_procurement_requires_exactly_one_supplier(self):
        draft = self.draft(kind="DIRECT")
        self.assertEqual(draft.status_code, 201, draft.data)
        pk = draft.data["id"]
        self.assertEqual(self.publish(pk, []).status_code, 400)
        self.assertEqual(self.publish(pk, [s.pk for s in self.suppliers[:2]]).status_code, 400)
        self.assertEqual(self.publish(pk, [self.suppliers[0].pk]).status_code, 200)
