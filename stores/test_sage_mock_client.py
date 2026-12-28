import shutil
import unittest

from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from sage_mock.testing import running_mock

from .models import SageSyncRecord
from .test_intake import create_receipt
from .test_verification import setup_receiving


@unittest.skipUnless(shutil.which("openssl"), "openssl is needed for the Sage mock's certificates")
class MockSageGrnSyncTests(APITestCase):
    def setUp(self):
        self.state, settings = self.enterContext(running_mock())
        self.enterContext(override_settings(
            **settings, SAGE_ENABLED=True, SAGE_CLIENT_CLASS="stores.sage_mock_client.MockSage300GrnClient",
        ))
        self.manager, _, _, self.order = setup_receiving()
        self.client.force_authenticate(self.manager)

    def test_verified_receipt_is_pushed_to_the_mock_once(self):
        receipt = create_receipt(self.order, self.manager, number="GRN-mock", quantities=(2,), verified=False)
        receipt.lines.update(accepted_qty=2, rejected_qty=0)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("stores-receipt-verify", args=[receipt.pk]))
        self.assertEqual(response.status_code, 200, response.data)

        record = SageSyncRecord.objects.get(receipt=receipt)
        self.assertEqual(record.status, SageSyncRecord.Status.SYNCED, record.last_error)
        self.assertEqual(record.sync_method, SageSyncRecord.SyncMethod.API)
        pushed = self.state.rows("PO/POReceipts")
        self.assertEqual(len(pushed), 1)
        self.assertEqual(pushed[0]["ReceiptNumber"], record.external_reference)
        self.assertEqual(pushed[0]["PurchaseOrderNumber"], self.order.reference)
        self.assertEqual(pushed[0]["IdempotencyKey"], receipt.number)
