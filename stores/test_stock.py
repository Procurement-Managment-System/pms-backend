from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

from django.db import close_old_connections
from django.urls import reverse
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from audit.models import AuditLog
from catalogue.models import CatalogueItem
from configuration.services import organisation_today
from departments.models import Department
from notifications.models import Notification, NotificationEvent
from suppliers.models import SupplierAccount

from .models import StockIssue, StockItem, StockMovement
from .test_intake import User, create_order, create_receipt, create_role_user
from .test_verification import setup_receiving


class StockTests(APITestCase):
    def setUp(self):
        self.manager, self.procurement, self.supplier, self.order = setup_receiving()
        self.department = Department.objects.create(name="Stores issue department", code="STORE-ISSUE")
        self.client.force_authenticate(self.manager)
        self.issues = reverse("stores-issue-list")

    def receive(self, order, number, quantities, *, accepted=None, catalogue=None):
        receipt = create_receipt(order, self.manager, number=number, quantities=quantities, verified=False)
        for index, line in enumerate(receipt.lines.all()):
            line.accepted_qty = quantities[index] if accepted is None else accepted[index]
            line.rejected_qty = line.received_qty - line.accepted_qty
            line.catalogue_item = catalogue
            line.save(update_fields=["accepted_qty", "rejected_qty", "catalogue_item"])
        url = reverse("stores-receipt-verify", args=[receipt.pk])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200, response.data)
        return url

    def issue(self, *pairs):
        return self.client.post(self.issues, {"department": self.department.pk, "lines": [
            {"stock_item": item.pk, "quantity": quantity} for item, quantity in pairs
        ]}, format="json")

    def test_str_06_receipt_accepts_only_accepted_units_and_retry_posts_once(self):
        url = self.receive(self.order, "GRN-stock", (5, 3), accepted=(2, 0))
        self.assertTrue(self.client.post(url).data["already_verified"])
        item = StockItem.objects.get()
        self.assertEqual(item.quantity_on_hand, 2)
        movement = item.movements.get()
        self.assertEqual((movement.movement_type, movement.balance_after), ("RECEIPT", 2))

    def test_str_06_receipts_merge_catalogue_lines_and_weight_cost(self):
        catalogue = CatalogueItem.objects.create(name="Stock item", code="STOCK")
        self.receive(self.order, "GRN-stock", (2, 1), catalogue=catalogue)
        second = create_order(self.procurement, self.supplier)
        second.lines[0]["unit_price"] = "20"
        second.save(update_fields=["lines"])
        self.receive(second, "GRN-second", (3,), catalogue=catalogue)
        item = StockItem.objects.get(catalogue_item=catalogue)
        self.assertEqual(item.quantity_on_hand, 6)
        self.assertEqual(item.average_unit_cost, Decimal("15.00"))
        self.assertEqual(item.movements.count(), 3)

    def test_str_06_custom_identity_and_invalid_price_preserve_average(self):
        self.receive(self.order, "GRN-stock", (2,))
        for index, (unit, price) in enumerate((("each", "NaN"), ("box", "30")), start=1):
            order = create_order(self.procurement, self.supplier)
            order.lines[0].update(name="ITEM 1", unit=unit, unit_price=price)
            order.save(update_fields=["lines"])
            self.receive(order, f"GRN-custom-{index}", (1,))
        each = StockItem.objects.get(unit="each")
        self.assertEqual((each.quantity_on_hand, each.average_unit_cost), (3, Decimal("10.00")))
        self.assertIsNone(each.movements.first().unit_cost)
        self.assertEqual(StockItem.objects.get(unit="box").quantity_on_hand, 1)

    def test_str_06_issue_records_cost_department_audit_and_reconciles_ledger(self):
        self.receive(self.order, "GRN-stock", (5,))
        item = StockItem.objects.get()
        result = self.issue((item, 2), (item, 1))
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data["department"], self.department.pk)
        self.assertEqual([(line["quantity"], line["unit_cost"], line["line_value"]) for line in result.data["lines"]],
                         [(3, "10.00", "30.00")])
        self.assertTrue(AuditLog.objects.filter(module="stores", object_type="stores.StockIssue",
                                                object_id=str(result.data["id"]), actor=self.manager).exists())
        item.refresh_from_db()
        balance = 0
        for movement in item.movements.order_by("created_at", "pk"):
            balance += movement.quantity if movement.direction == "IN" else -movement.quantity
            self.assertEqual(movement.balance_after, balance)
        self.assertEqual(balance, item.quantity_on_hand)
        self.assertEqual(item.quantity_on_hand, 2)
        self.assertEqual(item.movements.first().department, self.department)
        ledger = self.client.get(reverse("stores-stock-movements", args=[item.pk]), {
            "movement_type": "ISSUE", "date_from": organisation_today(), "date_to": organisation_today(),
        })
        self.assertEqual(ledger.data["count"], 1)
        self.assertEqual(self.client.get(self.issues, {"stock_item": item.pk}).data["count"], 1)

    def test_str_06_issue_shortages_are_atomic_and_check_merged_quantities(self):
        self.receive(self.order, "GRN-stock", (5, 3))
        item, other = StockItem.objects.order_by("-quantity_on_hand")
        for lines, requested in ((((item, 6),), 6), (((item, 3), (item, 3), (other, 1)), 6)):
            response = self.issue(*lines)
            self.assertEqual(response.status_code, 400, response.data)
            shortage = response.data["insufficient_stock"][0]
            self.assertEqual((int(shortage["stock_item"]), int(shortage["requested"]), int(shortage["available"])),
                             (item.pk, requested, 5))
            self.assertEqual(list(StockItem.objects.order_by("-quantity_on_hand").values_list("quantity_on_hand", flat=True)), [5, 3])
            self.assertEqual(StockMovement.objects.count(), 2)
            self.assertFalse(StockIssue.objects.exists())
        self.assertEqual(self.issue((item, 0)).status_code, 400)
        item.pk = max(item.pk, other.pk) + 1
        self.assertEqual(self.issue((item, 1)).status_code, 400)

    def test_str_06_reorder_level_validation_filter_audit_and_crossing_alert(self):
        self.receive(self.order, "GRN-stock", (5, 3))
        item, other = StockItem.objects.order_by("-quantity_on_hand")
        url = reverse("stores-stock-detail", args=[item.pk])
        for invalid in (-1, 1.5):
            self.assertEqual(self.client.patch(url, {"reorder_level": invalid}, format="json").status_code, 400)
        self.assertEqual(self.client.patch(url, {"reorder_level": 3}).status_code, 200)
        self.assertTrue(AuditLog.objects.filter(module="stores", object_type="stores.StockItem",
                                                object_id=str(item.pk), actor=self.manager).exists())
        alerts = Notification.objects.filter(event=NotificationEvent.LOW_STOCK)
        self.assertEqual(self.issue((item, 2)).status_code, 201)
        self.assertEqual(self.issue((item, 1), (other, 1)).status_code, 201)
        self.assertEqual(list(alerts.values_list("recipient_id", flat=True)), [self.manager.pk])
        result = self.client.get(reverse("stores-stock-list"), {"low_stock": "true"})
        self.assertEqual([row["id"] for row in result.data["results"]], [item.pk])
        self.assertEqual(self.client.patch(url, {"reorder_level": None}, format="json").status_code, 200)

    def test_str_06_stock_and_issue_routes_enforce_reader_and_writer_roles(self):
        self.receive(self.order, "GRN-stock", (5,))
        item = StockItem.objects.get()
        issue = self.issue((item, 1))
        self.assertEqual(issue.status_code, 201, issue.data)
        external = create_role_user("stock-supplier", "Supplier")
        SupplierAccount.objects.create(user=external, supplier=self.supplier)
        plain = User.objects.create_user(username="stock-plain")
        detail = reverse("stores-stock-detail", args=[item.pk])
        read_urls = [reverse("stores-stock-list"), detail, self.issues,
                     reverse("stores-stock-movements", args=[item.pk]),
                     reverse("stores-issue-detail", args=[issue.data["id"]])]
        for actor in (None, external, plain, self.procurement):
            self.client.force_authenticate(actor)
            denied = (401, 403) if actor is None else (403,)
            for url in read_urls:
                self.assertIn(self.client.get(url).status_code, (200,) if actor == self.procurement else denied)
            self.assertIn(self.issue((item, 1)).status_code, denied)
            self.assertIn(self.client.patch(detail, {"reorder_level": 0}).status_code, denied)


class ConcurrentStockIssueTests(APITransactionTestCase):
    def test_str_06_concurrent_issues_cannot_exceed_available_stock(self):
        manager = create_role_user("stock-race-manager", "Store Manager")
        department = Department.objects.create(name="Stock race department", code="STOCK-RACE")
        item = StockItem.objects.create(item_name="Race item", quantity_on_hand=5)
        barrier = Barrier(2)

        def issue():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=manager.pk))
                barrier.wait(timeout=30)
                return client.post(reverse("stores-issue-list"), {
                    "department": department.pk, "lines": [{"stock_item": item.pk, "quantity": 4}],
                }, format="json").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(issue) for _ in range(2)]
            self.assertCountEqual([future.result(timeout=60) for future in futures], [201, 400])
        item.refresh_from_db()
        self.assertEqual(item.quantity_on_hand, 1)
        self.assertEqual(sum(item.movements.values_list("quantity", flat=True)), 4)
