from decimal import Decimal

from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from catalogue.models import CatalogueItem
from suppliers.models import SupplierAccount

from .models import StockItem, StockMovement
from .test_intake import User, create_role_user
from .test_verification import setup_receiving


class StockAdjustmentTests(APITestCase):
    def setUp(self):
        self.manager, self.procurement, self.supplier, _ = setup_receiving()
        self.client.force_authenticate(self.manager)
        self.url = reverse("stores-stock-adjustments")

    def adjust(self, **data):
        return self.client.post(self.url, data, format="json")

    def test_str_06_adjustment_requires_a_reason_and_positive_unit_cost(self):
        payload = {"item_name": "New item", "unit": "each", "quantity_delta": 2}
        for data, field in (
            ({**payload, "unit_cost": 4}, "reason"),
            ({**payload, "reason": "Opening"}, "unit_cost"),
            ({**payload, "reason": "Opening", "unit_cost": 4, "quantity_delta": 0}, "quantity_delta"),
        ):
            response = self.adjust(**data)
            self.assertEqual(response.status_code, 400)
            self.assertIn(field, response.data)
        self.assertFalse(StockItem.objects.exists())

    def test_str_06_adjustment_opens_item_weights_cost_and_records_audit(self):
        opened = self.adjust(item_name="On shelf", unit="each", quantity_delta=3, unit_cost="10", reason="Opening")
        self.assertEqual(opened.status_code, 201, opened.data)
        item = StockItem.objects.get()
        added = self.adjust(stock_item=item.pk, quantity_delta=2, unit_cost="20", reason="Count correction")
        self.assertEqual(added.status_code, 201, added.data)
        removed = self.adjust(stock_item=item.pk, quantity_delta=-1, reason="Damage")
        self.assertEqual(removed.status_code, 201, removed.data)
        item.refresh_from_db()
        self.assertEqual((item.quantity_on_hand, item.average_unit_cost), (4, Decimal("14")))
        self.assertEqual(removed.data["direction"], "OUT")
        self.assertEqual(removed.data["balance_after"], 4)
        self.assertEqual(AuditLog.objects.filter(module="stores", object_type="stores.StockMovement",
                                                 actor=self.manager, action=AuditLog.Action.CREATE).count(), 3)

    def test_str_06_adjustment_rejects_negative_balance_without_mutation(self):
        catalogue = CatalogueItem.objects.create(name="Opening stock", unit="box")
        opened = self.adjust(catalogue_item=catalogue.pk, quantity_delta=2, unit_cost="5", reason="Opening")
        self.assertEqual(opened.status_code, 201, opened.data)
        item = StockItem.objects.get(catalogue_item=catalogue)
        denied = self.adjust(stock_item=item.pk, quantity_delta=-3, reason="Count correction")
        self.assertEqual(denied.status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.quantity_on_hand, 2)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_str_06_adjustments_are_store_manager_only(self):
        supplier = create_role_user("adjustment-supplier", "Supplier")
        SupplierAccount.objects.create(user=supplier, supplier=self.supplier)
        plain = User.objects.create_user(username="adjustment-plain")
        for user in (None, supplier, plain, self.procurement):
            self.client.force_authenticate(user)
            result = self.adjust(item_name="Private", unit="each", quantity_delta=1, unit_cost=0, reason="Opening")
            self.assertIn(result.status_code, (401, 403) if user is None else (403,))
        self.assertFalse(StockMovement.objects.exists())
