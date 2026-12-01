"""P5: Budget Holders list dispatched purchase orders for their budget departments."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from departments.models import CostCenter, Department
from requisitions.models import PurchaseOrder, Requisition
from suppliers.models import Supplier, SupplierAccount

User = get_user_model()
URL = "/api/budget-holder/purchase-orders/"


def user_in(name, *groups):
    user = User.objects.create_user(username=name)
    for group in groups:
        user.groups.add(Group.objects.get_or_create(name=group)[0])
    return user


class P5BudgetHolderOrderTests(APITestCase):
    def setUp(self):
        self.holder = user_in("p5-holder", "Budget Holder")
        self.other_holder = user_in("p5-other-holder", "Budget Holder")
        self.procurement = user_in("p5-procurement", "Procurement Officer")
        self.science = Department.objects.create(name="P5 Science", code="P5S")
        self.arts = Department.objects.create(name="P5 Arts", code="P5A")
        self.sports = Department.objects.create(name="P5 Sports", code="P5P")
        CostCenter.objects.create(name="Science lab", code="P5-SCI", department=self.science, owner=self.holder)
        CostCenter.objects.create(name="Arts studio", code="P5-ART", department=self.arts, owner=self.holder)
        CostCenter.objects.create(name="Sports field", code="P5-SPO", department=self.sports, owner=self.other_holder)
        CostCenter.objects.create(name="Old arts", code="P5-OLD", department=self.sports, owner=self.holder, is_active=False)
        self.supplier = Supplier.objects.create(name="Kampala Lab Supplies", email="p5-lab@example.test", status="ACTIVE")
        self.other_supplier = Supplier.objects.create(name="Entebbe Paints", email="p5-paint@example.test", status="ACTIVE")
        self.client.force_authenticate(self.holder)

    def order(self, department, *, title="Microscopes", supplier=None, dispatched=True, receiving=None, days=0):
        supplier = supplier or self.supplier
        requisition = Requisition.objects.create(
            requester=self.procurement, title=title, department=department, status=Requisition.Status.APPROVED,
        )
        order = PurchaseOrder.objects.create(
            requisition=requisition, supplier=supplier, supplier_name=supplier.name, supplier_email=supplier.email,
            requisition_title=title, department_name=department.name, lines=[], total="1500000.50",
            delivery_address="Main store", terms="30 days", generated_by=self.procurement,
            delivery_status=PurchaseOrder.DeliveryStatus.SENT if dispatched else PurchaseOrder.DeliveryStatus.PENDING,
            dispatched_at=timezone.now() - timedelta(days=days) if dispatched else None,
            dispatched_by=self.procurement if dispatched else None,
            receiving_status=receiving or PurchaseOrder.ReceivingStatus.NOT_RECEIVED,
            expected_delivery_date=timezone.localdate() + timedelta(days=7),
        )
        return order

    def ids(self, params=None):
        response = self.client.get(URL, params or {})
        self.assertEqual(response.status_code, 200, response.data)
        return [row["id"] for row in response.data["results"]]

    def test_p5_rows_have_the_documented_fields(self):
        order = self.order(self.science)
        row = self.client.get(URL).data["results"][0]
        self.assertEqual(row, {
            "id": order.pk, "requisition": order.requisition_id, "reference": f"PO-{order.pk:06d}",
            "title": "Microscopes", "supplier_name": "Kampala Lab Supplies", "total": "1500000.50",
            "currency": "UGX", "status": "DISPATCHED", "receiving_status": "NOT_RECEIVED",
            "expected_delivery_date": order.expected_delivery_date.isoformat(),
        })

    def test_p5_scope_isolation_and_dispatched_only(self):
        mine = [self.order(self.science, days=2), self.order(self.arts, days=1)]
        self.order(self.science, dispatched=False)
        others = self.order(self.sports)  # Another holder's active cost centre; mine there is inactive.
        self.assertEqual(self.ids(), [mine[1].pk, mine[0].pk])
        self.client.force_authenticate(self.other_holder)
        self.assertEqual(self.ids(), [others.pk])

    def test_detail_requires_dispatched_order_in_holder_scope(self):
        order = self.order(self.science)
        undispatched = self.order(self.science, dispatched=False)
        external = self.order(self.sports)
        response = self.client.get(f"{URL}{order.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["reference"], order.reference)
        self.assertEqual(response.data["total"], "1500000.50")
        self.assertEqual(response.data["delivery_address"], "Main store")
        self.assertEqual(self.client.get(f"{URL}{external.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"{URL}{undispatched.pk}/").status_code, 404)
        self.assertEqual(self.client.patch(f"{URL}{order.pk}/", {}).status_code, 405)

    def test_unattributed_order_is_hidden_in_a_department_with_multiple_owners(self):
        order = self.order(self.science)
        CostCenter.objects.create(
            name="Other lab", code="P5-OTHER-LAB", department=self.science, owner=self.other_holder,
        )
        self.assertNotIn(order.pk, self.ids())
        self.assertEqual(self.client.get(f"{URL}{order.pk}/").status_code, 404)

    def test_p5_department_filter(self):
        science = self.order(self.science)
        self.order(self.arts)
        self.assertEqual(self.ids({"department": self.science.pk}), [science.pk])
        self.assertEqual(self.client.get(URL, {"department": self.sports.pk}).status_code, 403)
        self.assertEqual(self.client.get(URL, {"department": "abc"}).status_code, 400)

    def test_p5_search_filter(self):
        microscopes = self.order(self.science, title="Microscopes")
        paints = self.order(self.arts, title="Paint brushes", supplier=self.other_supplier)
        self.assertEqual(self.ids({"q": "microscope"}), [microscopes.pk])
        self.assertEqual(self.ids({"q": "ENTEBBE"}), [paints.pk])
        self.assertEqual(self.ids({"q": f"PO-{paints.pk:06d}"}), [paints.pk])
        self.assertEqual(self.ids({"q": "no such order"}), [])

    def test_p5_receiving_status_filter(self):
        self.order(self.science)
        partial = self.order(self.science, receiving=PurchaseOrder.ReceivingStatus.PARTIALLY_RECEIVED)
        self.assertEqual(self.ids({"receiving_status": "PARTIALLY_RECEIVED"}), [partial.pk])
        self.assertEqual(self.client.get(URL, {"receiving_status": "LOST"}).status_code, 400)

    def test_p5_pagination(self):
        for day in range(5):
            self.order(self.science, days=day)
        first = self.client.get(URL, {"page_size": 2}).data
        self.assertEqual(first["count"], 5)
        self.assertEqual(len(first["results"]), 2)
        last = self.client.get(URL, {"page_size": 2, "page": 3}).data
        self.assertEqual(len(last["results"]), 1)
        self.assertIsNone(last["next"])

    def test_p5_query_count_is_fixed_for_5_and_50_orders(self):
        def count():
            with CaptureQueriesContext(connection) as context:
                self.assertEqual(self.client.get(URL, {"page_size": 100}).status_code, 200)
            return len(context.captured_queries)

        for _ in range(5):
            self.order(self.science)
        count()  # Warm one-time lookups.
        small = count()
        for _ in range(45):
            self.order(self.arts)
        self.assertEqual(count(), small)

    def test_p5_other_roles_are_denied(self):
        self.order(self.science)
        supplier = Supplier.objects.create(name="P5 Supplier", email="p5-sup@example.test", status="ACTIVE")
        supplier_user = user_in("p5-supplier", "Supplier")
        SupplierAccount.objects.create(user=supplier_user, supplier=supplier)
        store_holder = user_in("p5-store", "Store Manager", "Budget Holder")
        for user in (supplier_user, store_holder, user_in("p5-plain"), self.procurement):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user)
                self.assertEqual(self.client.get(URL).status_code, 403)
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(URL).status_code, (401, 403))
