from types import SimpleNamespace

from django.test import SimpleTestCase

from .serializers import PurchaseOrderSerializer


class PurchaseOrderSerializerTests(SimpleTestCase):
    def test_cfo_signature_is_required_for_award_backed_orders(self):
        serializer = PurchaseOrderSerializer()

        self.assertTrue(serializer.get_requires_cfo_signature(SimpleNamespace(award_id=12)))
        self.assertFalse(serializer.get_requires_cfo_signature(SimpleNamespace(award_id=None)))
