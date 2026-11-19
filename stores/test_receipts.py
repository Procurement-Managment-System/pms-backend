from datetime import datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from catalogue.models import CatalogueCategory, CatalogueItem
from configuration.services import organisation_today
from requisitions.models import RequisitionItem
from requisitions.orders import purchase_order_line_key
from suppliers.models import Supplier, SupplierAccount

from .models import GoodsReceipt
from .test_intake import create_order, create_receipt, create_role_user

User = get_user_model()


class DraftGoodsReceiptTests(APITestCase):
    def setUp(self):
        self.manager = create_role_user("receipt-manager", "Store Manager")
        self.procurement = create_role_user("receipt-procurement", "Procurement Officer")
        self.supplier = Supplier.objects.create(name="Receipt supplies", email="receipts@example.test", status="ACTIVE")
        self.order = create_order(self.procurement, self.supplier)
        self.url = reverse("stores-receipt-list")
        self.client.force_authenticate(self.manager)

    def line(self, index=0, quantity=1, **overrides):
        return {
            "po_line_key": purchase_order_line_key(self.order.lines[index]["requisition_item"]),
            "received_qty": quantity, "accepted_qty": quantity, "rejected_qty": 0,
            **overrides,
        }

    def post(self, lines=None, **overrides):
        return self.client.post(self.url, {
            "purchase_order": self.order.pk, "delivery_type": "PARTIAL",
            "lines": [self.line()] if lines is None else lines, **overrides,
        }, format="json")

    def detail_url(self, receipt_id):
        return reverse("stores-receipt-detail", args=[receipt_id])

    def assert_audit(self, receipt_id, action):
        self.assertTrue(AuditLog.objects.filter(
            module="stores", object_id=str(receipt_id), action=action, actor=self.manager,
        ).exists())

    def test_str_02_partial_receipt_saves_progress_and_audit(self):
        response = self.post()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], "DRAFT")
        self.assertEqual(response.data["delivery_type"], "PARTIAL")
        self.assertEqual(response.data["received_by"], self.manager.pk)
        self.assertEqual(response.data["lines"][0]["previously_received_qty"], 0)
        self.assertEqual(response.data["lines"][0]["outstanding_qty"], 4)
        self.assert_audit(response.data["id"], AuditLog.Action.CREATE)

    def test_str_02_later_draft_uses_verified_progress_only(self):
        self.assertEqual(self.post().status_code, 201)
        create_receipt(self.order, self.manager, number="GRN-prior", quantities=(2, 1))
        response = self.post()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["lines"][0]["previously_received_qty"], 2)
        self.assertEqual(response.data["lines"][0]["outstanding_qty"], 2)

    def test_str_02_full_delivery_rejected_when_short(self):
        for lines in ([self.line(quantity=4), self.line(1, 3)], [self.line(quantity=5)]):
            with self.subTest(lines=lines):
                response = self.post(lines, delivery_type="FULL")
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("delivery_type", response.data)
        self.assertFalse(GoodsReceipt.objects.exists())

    def test_str_02_full_delivery_accepts_cumulative_coverage(self):
        create_receipt(self.order, self.manager, number="GRN-prior", quantities=(2, 3))
        response = self.post([self.line(quantity=3)], delivery_type="FULL")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["lines"][0]["previously_received_qty"], 2)
        self.assertEqual(response.data["lines"][0]["outstanding_qty"], 0)

    def test_str_02_accepted_plus_rejected_must_equal_received(self):
        response = self.post([self.line(rejected_qty=1)])
        self.assertEqual(response.status_code, 400)
        self.assertIn("must equal", str(response.data["lines"]))

    def test_str_02_duplicate_po_line_key_is_rejected(self):
        response = self.post([self.line(), self.line()])
        self.assertEqual(response.status_code, 400)
        self.assertIn("duplicate", str(response.data["lines"]))

    def test_str_02_unknown_po_line_key_is_rejected(self):
        unused_key = max(line["requisition_item"] for line in self.order.lines) + 1
        response = self.post([self.line(po_line_key=purchase_order_line_key(unused_key))])
        self.assertEqual(response.status_code, 400)
        self.assertIn("does not exist", str(response.data["lines"]))

    def test_str_02_negative_quantities_are_rejected(self):
        for name in ("received_qty", "accepted_qty", "rejected_qty"):
            with self.subTest(field=name):
                response = self.post([self.line() | {name: -1}])
                self.assertEqual(response.status_code, 400)
                self.assertIn(name, response.data["lines"][0])

    def test_str_02_all_zero_quantities_are_rejected(self):
        response = self.post([self.line(quantity=0)])
        self.assertEqual(response.status_code, 400)
        self.assertIn("positive received quantity", str(response.data["lines"]))

    def test_str_02_over_delivery_is_saved_and_flagged(self):
        create_receipt(self.order, self.manager, number="GRN-prior", quantities=(2, 1))
        response = self.post([self.line(quantity=5)])
        self.assertEqual(response.status_code, 201, response.data)
        detail = self.client.get(self.detail_url(response.data["id"]))
        line = detail.data["lines"][0]
        self.assertTrue(line["over_delivery"])
        self.assertEqual(line["over_delivery_qty"], 2)
        self.assertEqual(line["received_qty"], 5)

    def test_str_02_ineligible_orders_are_rejected(self):
        generated = create_order(self.procurement, self.supplier, dispatched=False)
        disputed = create_order(self.procurement, self.supplier, disputed=True)
        create_receipt(self.order, self.manager, number="GRN-complete", quantities=(5, 3))
        for order, message in ((generated, "not been dispatched"), (disputed, "disputed"), (self.order, "fully received")):
            with self.subTest(order=order.pk):
                self.order = order
                response = self.post()
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, str(response.data["purchase_order"]))

    def test_str_02_client_cannot_override_purchase_order_snapshots(self):
        item = RequisitionItem.objects.get(pk=self.order.lines[0]["requisition_item"])
        category = CatalogueCategory.objects.create(code="CAT-RECEIPTS", name="Receipt category")
        catalogue_item = CatalogueItem.objects.create(code="ITM-RECEIPTS", name="Catalogue item", category_record=category)
        item.catalogue_item = catalogue_item
        item.save(update_fields=["catalogue_item"])
        response = self.post([self.line(
            catalogue_item=None, item_name="Fake name", unit="wrong", ordered_qty=999,
            previously_received_qty=999,
        )], number="Fake number", status="VERIFIED", received_by=self.procurement.pk)
        self.assertEqual(response.status_code, 201, response.data)
        row = response.data["lines"][0]
        self.assertEqual(row["catalogue_item"], catalogue_item.pk)
        self.assertEqual(row["item_name"], self.order.lines[0]["name"])
        self.assertEqual(row["unit"], "each")
        self.assertEqual(row["ordered_qty"], 5)
        self.assertEqual(row["previously_received_qty"], 0)
        self.assertEqual(response.data["status"], "DRAFT")
        self.assertEqual(response.data["received_by"], self.manager.pk)
        self.assertNotEqual(response.data["number"], "Fake number")

    def test_str_02_grn_numbers_are_generated_and_unique(self):
        numbers = []
        for _ in range(2):
            response = self.post()
            self.assertEqual(response.status_code, 201, response.data)
            self.assertRegex(response.data["number"], r"^GRN-[0-9]{4,}$")
            numbers.append(response.data["number"])
        self.assertNotEqual(*numbers)

    def test_str_02_patch_revalidates_and_updates_draft_lines_and_audit(self):
        created = self.post([self.line(), self.line(1)])
        self.assertEqual(created.status_code, 201, created.data)
        receipt_id = created.data["id"]
        url = self.detail_url(receipt_id)
        bad = self.client.patch(url, {"delivery_type": "FULL"}, format="json")
        self.assertEqual(bad.status_code, 400)
        incomplete = self.client.patch(url, {"lines": [{"po_line_key": {}}]}, format="json")
        self.assertEqual(incomplete.status_code, 400)
        response = self.client.patch(url, {"notes": "Checked", "lines": [self.line(quantity=3)]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["notes"], "Checked")
        self.assertEqual(len(response.data["lines"]), 1)
        self.assertEqual(response.data["lines"][0]["received_qty"], 3)
        self.assertEqual(response.data["lines"][0]["id"], created.data["lines"][0]["id"])
        self.assert_audit(receipt_id, AuditLog.Action.UPDATE)

    def test_str_02_verified_receipt_patch_returns_conflict_and_changes_nothing(self):
        receipt = create_receipt(self.order, self.manager, number="GRN-verified", quantities=(1,))
        response = self.client.patch(self.detail_url(receipt.pk), {"notes": "New notes"}, format="json")
        self.assertEqual(response.status_code, 409)
        receipt.refresh_from_db()
        self.assertEqual(receipt.notes, "")
        self.assertEqual(receipt.lines.get().received_qty, 1)
        self.assertFalse(AuditLog.objects.filter(module="stores", object_id=str(receipt.pk)).exists())

    def test_str_02_list_filters_and_search_use_kampala_date_boundaries(self):
        today = organisation_today()
        midnight = datetime.combine(today, time.min, ZoneInfo("Africa/Kampala")).astimezone(dt_timezone.utc)
        target = create_receipt(
            self.order, self.manager, number="GRN-warehouse", quantities=(1,),
            verified=False, received_at=midnight,
        )
        create_receipt(
            self.order, self.manager, number="GRN-yesterday", quantities=(1,),
            verified=False, received_at=midnight - timedelta(seconds=1),
        )
        create_receipt(
            self.order, self.manager, number="GRN-tomorrow", quantities=(1,),
            verified=False, received_at=midnight + timedelta(days=1),
        )
        create_receipt(self.order, self.manager, number="GRN-verified", quantities=(1,), received_at=midnight)
        other_supplier = Supplier.objects.create(name="Other", email="other-receipts@example.test")
        another_order = create_order(self.procurement, other_supplier)
        create_receipt(another_order, self.manager, number="GRN-other", quantities=(1,), verified=False, received_at=midnight)
        response = self.client.get(self.url, {
            "date_from": today.isoformat(), "date_to": today.isoformat(), "status": "DRAFT",
            "po_number": self.order.reference, "supplier": self.supplier.pk,
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row["id"] for row in response.data["results"]], [target.pk])
        search = self.client.get(self.url, {"search": "warehouse"})
        self.assertEqual([row["id"] for row in search.data["results"]], [target.pk])
        for params, expected in (
            ({"status": "VERIFIED"}, {"GRN-verified"}),
            ({"po_number": another_order.reference}, {"GRN-other"}),
            ({"supplier": other_supplier.pk}, {"GRN-other"}),
        ):
            with self.subTest(params=params):
                result = self.client.get(self.url, params)
                self.assertEqual({row["number"] for row in result.data["results"]}, expected)

    def test_str_02_procurement_may_read_receipts_but_cannot_write(self):
        receipt = create_receipt(self.order, self.manager, number="GRN-draft", quantities=(1,), verified=False)
        self.procurement.is_staff = True
        self.procurement.save(update_fields=["is_staff"])
        self.client.force_authenticate(self.procurement)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.get(self.detail_url(receipt.pk)).status_code, 200)
        self.assertEqual(self.post().status_code, 403)
        self.assertEqual(self.client.patch(self.detail_url(receipt.pk), {"notes": "Denied"}).status_code, 403)

    def test_str_02_receipt_routes_reject_anonymous_supplier_and_plain_internal(self):
        receipt = create_receipt(self.order, self.manager, number="GRN-draft", quantities=(1,), verified=False)
        supplier = create_role_user("receipts-supplier", "Supplier")
        SupplierAccount.objects.create(user=supplier, supplier=self.supplier)
        plain = User.objects.create_user(username="receipts-plain")
        for actor in (None, supplier, plain):
            self.client.force_authenticate(actor)
            allowed = (401, 403) if actor is None else (403,)
            routes = (
                ("get", self.url), ("post", self.url),
                ("get", self.detail_url(receipt.pk)), ("patch", self.detail_url(receipt.pk)),
            )
            for method, url in routes:
                with self.subTest(actor=actor, method=method, url=url):
                    self.assertIn(getattr(self.client, method)(url).status_code, allowed)
