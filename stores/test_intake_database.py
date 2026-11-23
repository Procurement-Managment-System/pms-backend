"""P2(c): the Stores intake list filters eligibility in the database."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APITestCase

from requisitions.models import PurchaseOrder
from suppliers.models import Supplier

from .services import is_receiving_eligible, po_line_progress, purchase_order_matches, verified_receipt_totals
from .test_intake import create_order, create_receipt, create_role_user


def python_rule(query=""):
    """The previous in-Python eligibility rule, kept here as the reference."""
    query = query.strip().casefold()
    orders = PurchaseOrder.objects.filter(dispatched_at__isnull=False).order_by("-generated_at", "-pk")
    candidates = [order for order in orders if not query or purchase_order_matches(order, query)]
    received = verified_receipt_totals([order.pk for order in candidates])
    result = []
    for order in candidates:
        progress = list(po_line_progress(order, received.get(order.pk, {})))
        if is_receiving_eligible(order, progress):
            result.append((order.pk, sum(line["outstanding_qty"] for line in progress)))
    return result


class P2IntakeDatabaseTests(APITestCase):
    def setUp(self):
        self.manager = create_role_user("p2-intake-store", "Store Manager")
        self.procurement = create_role_user("p2-intake-procurement", "Procurement Officer")
        self.supplier = Supplier.objects.create(name="P2 Intake Supplies", email="p2-intake@example.test", status="ACTIVE")
        self.other_supplier = Supplier.objects.create(name="Kampala Hardware", email="p2-hw@example.test", status="ACTIVE")
        self.url = reverse("stores-purchase-order-list")
        self.client.force_authenticate(self.manager)

    def api_rows(self, query=""):
        response = self.client.get(self.url, {"q": query})
        self.assertEqual(response.status_code, 200)
        return [(row["id"], row["outstanding_qty"]) for row in response.data["results"]], response.data["count"]

    def build_mixture(self):
        create_order(self.procurement, self.supplier)  # dispatched, nothing received
        create_order(self.procurement, self.supplier, dispatched=False)  # generated only
        create_order(self.procurement, self.supplier, acknowledged=True)  # acknowledged
        create_order(self.procurement, self.supplier, disputed=True)  # disputed
        partial = create_order(self.procurement, self.other_supplier)
        create_receipt(partial, self.manager, number="GRN-P2-1", quantities=(2, 3))
        partial.receiving_status = PurchaseOrder.ReceivingStatus.PARTIALLY_RECEIVED
        partial.save(update_fields=["receiving_status"])
        full = create_order(self.procurement, self.supplier)
        create_receipt(full, self.manager, number="GRN-P2-2", quantities=(5, 3))
        full.receiving_status = PurchaseOrder.ReceivingStatus.RECEIVED
        full.save(update_fields=["receiving_status"])
        draft_only = create_order(self.procurement, self.supplier)
        create_receipt(draft_only, self.manager, number="GRN-P2-3", quantities=(5, 3), verified=False)
        over = create_order(self.procurement, self.other_supplier, quantities=(2,))
        create_receipt(over, self.manager, number="GRN-P2-4", quantities=(4,))
        over.receiving_status = PurchaseOrder.ReceivingStatus.PARTIALLY_RECEIVED
        over.save(update_fields=["receiving_status"])
        return partial

    def test_p2_database_rule_matches_the_python_rule(self):
        partial = self.build_mixture()
        for query in ("", "kampala", "P2 INTAKE", f"REQ-{partial.requisition_id:04d}", "engineering", "nothing-matches"):
            with self.subTest(query=query):
                rows, count = self.api_rows(query)
                expected = python_rule(query)
                self.assertEqual(rows, expected)
                self.assertEqual(count, len(expected))
        partial_row = dict(self.api_rows()[0])[partial.pk]
        self.assertEqual(partial_row, 3)

    def test_p2_counts_and_pagination_follow_the_database(self):
        for _ in range(23):
            create_order(self.procurement, self.supplier)
        create_order(self.procurement, self.supplier, disputed=True)
        first = self.client.get(self.url).data
        self.assertEqual(first["count"], 23)
        self.assertEqual(len(first["results"]), 20)
        last = self.client.get(self.url, {"page": 2}).data
        self.assertEqual(len(last["results"]), 3)
        self.assertIsNone(last["next"])
        ids = [row["id"] for row in first["results"] + last["results"]]
        self.assertEqual(ids, [pk for pk, _ in python_rule()])

    def test_p2_query_count_is_fixed_for_5_and_50_orders(self):
        def count_queries():
            with CaptureQueriesContext(connection) as context:
                self.assertEqual(self.client.get(self.url).status_code, 200)
            return len(context.captured_queries)

        for _ in range(5):
            create_order(self.procurement, self.supplier)
        count_queries()  # The first request also warms one-time lookups.
        small = count_queries()
        for _ in range(45):
            create_order(self.procurement, self.supplier)
        self.assertEqual(count_queries(), small)
