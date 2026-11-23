from decimal import Decimal

from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from configuration.models import SystemSetting
from suppliers.models import SupplierAccount

from .models import VendorScore
from .services import VENDOR_SCORE_CRITERIA
from .test_intake import User, create_order, create_receipt, create_role_user
from .test_verification import setup_receiving


class VendorScoringTests(APITestCase):
    def setUp(self):
        self.manager, self.procurement, self.supplier, self.order = setup_receiving()
        self.receipt = create_receipt(self.order, self.manager, number="GRN-scored", quantities=(1,))
        self.url = self.score_url(self.receipt)
        self.client.force_authenticate(self.manager)

    def score_url(self, receipt):
        return reverse("stores-receipt-score", args=[receipt.pk])

    def values(self):
        return dict(zip(VENDOR_SCORE_CRITERIA, (1, 2, 3, 4)))

    def weights(self, values):
        for criterion, value in zip(VENDOR_SCORE_CRITERIA, values):
            SystemSetting.objects.update_or_create(
                key=f"stores.vendor_score.weight.{criterion}",
                defaults={"value": str(value), "value_type": SystemSetting.ValueType.DECIMAL},
            )

    def test_str_04_score_only_after_verification_and_unscored_get_returns_404(self):
        draft = create_receipt(self.order, self.manager, number="GRN-draft", quantities=(1,), verified=False)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        response = self.client.post(self.score_url(draft), self.values())
        self.assertEqual(response.status_code, 409, response.data)
        self.assertFalse(VendorScore.objects.exists())

    def test_str_04_score_is_once_only_with_equal_weights_and_audit(self):
        response = self.client.post(self.url, self.values(), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["overall"], "2.50")
        self.assertEqual(response.data["supplier"], self.supplier.pk)
        self.assertEqual(response.data["scored_by"], self.manager.pk)
        self.assertEqual(self.client.get(self.url).data, response.data)
        self.assertEqual(self.client.post(self.url, {**self.values(), "quality": 5}).status_code, 409)
        score = VendorScore.objects.get()
        self.assertEqual(score.quality, 2)
        self.assertEqual(AuditLog.objects.filter(
            module="stores", object_type="stores.VendorScore", object_id=str(score.pk),
            action=AuditLog.Action.CREATE, actor=self.manager,
        ).count(), 1)

    def test_str_04_score_validates_each_criterion(self):
        for name in VENDOR_SCORE_CRITERIA:
            for value in (0, 6, 1.5, None):
                with self.subTest(criterion=name, value=value):
                    payload = self.values()
                    if value is None:
                        payload.pop(name)
                    else:
                        payload[name] = value
                    response = self.client.post(self.url, payload, format="json")
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertIn(name, response.data)
        self.assertFalse(VendorScore.objects.exists())

    def test_str_04_score_uses_custom_system_weights(self):
        self.weights((1, 2, 3, 1))
        response = self.client.post(self.url, self.values())
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["overall"], "2.57")

    def test_str_04_score_falls_back_when_all_weights_are_nonpositive(self):
        self.weights((0, 0, -4, 0))
        response = self.client.post(self.url, self.values())
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["overall"], "2.50")

    def test_str_04_score_access_and_supplier_portal_does_not_expose_scores(self):
        self.assertEqual(self.client.post(self.url, self.values()).status_code, 201)
        supplier_user = create_role_user("score-supplier", "Supplier")
        SupplierAccount.objects.create(user=supplier_user, supplier=self.supplier)
        plain = User.objects.create_user(username="score-plain")
        for actor in (None, plain, supplier_user, self.procurement):
            self.client.force_authenticate(actor)
            expected = (401, 403) if actor is None else (403,)
            self.assertIn(self.client.post(self.url, self.values()).status_code, expected)
            self.assertIn(self.client.get(self.url).status_code, (200,) if actor == self.procurement else expected)
        self.client.force_authenticate(supplier_user)
        for url in (
            reverse("supplier-purchase-order-list"),
            reverse("supplier-purchase-order-detail", args=[self.order.pk]),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("score", str(response.json()).lower())
        self.assertEqual(self.client.get(reverse("supplier-performance")).status_code, 403)

    def test_str_04_supplier_performance_reports_score_totals_and_missing_scores(self):
        self.assertEqual(self.client.post(self.url, self.values()).status_code, 201)
        other_receipt = create_receipt(self.order, self.manager, number="GRN-other", quantities=(1,))
        high = dict.fromkeys(VENDOR_SCORE_CRITERIA, 4)
        self.assertEqual(self.client.post(self.score_url(other_receipt), high).status_code, 201)
        other_supplier = type(self.supplier).objects.create(name="Unscored supplier", email="unscored@example.test")
        create_order(self.procurement, other_supplier)
        self.client.force_authenticate(self.procurement)
        response = self.client.get(reverse("supplier-performance"))
        self.assertEqual(response.status_code, 200, response.data)
        results = {row["id"]: row for row in response.data["suppliers"]}
        self.assertEqual(results[self.supplier.pk]["scored_receipts"], 2)
        self.assertEqual(results[self.supplier.pk]["average_vendor_score"], Decimal("3.25"))
        self.assertEqual(results[other_supplier.pk]["scored_receipts"], 0)
        self.assertIsNone(results[other_supplier.pk]["average_vendor_score"])
        self.assertEqual(response.data["summary"]["scored_receipts"], 2)
        empty = self.client.get(reverse("supplier-performance"), {"supplier": other_supplier.pk})
        self.assertIsNone(empty.data["summary"]["average_vendor_score"])
