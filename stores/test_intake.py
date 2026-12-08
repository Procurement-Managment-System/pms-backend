from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from configuration.services import organisation_today
from requisitions.models import PurchaseOrder, Requisition, RequisitionItem
from requisitions.orders import purchase_order_line_key
from suppliers.models import Supplier, SupplierAccount

from .models import GoodsReceipt, GoodsReceiptLine
from .views import StorePurchaseOrderListView

User = get_user_model()


def create_role_user(username, role):
    user = User.objects.create_user(username=username)
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def create_order(owner, supplier, *, dispatched=True, acknowledged=False, disputed=False, quantities=(5, 3)):
    requisition = Requisition.objects.create(requester=owner, title="Goods request")
    items = [
        RequisitionItem.objects.create(
            requisition=requisition, custom_name=f"Item {index}", unit="each", quantity=quantity,
        )
        for index, quantity in enumerate(quantities, start=1)
    ]
    now = timezone.now()
    return PurchaseOrder.objects.create(
        requisition=requisition, supplier=supplier, supplier_name=supplier.name,
        supplier_email=supplier.email, requisition_title=requisition.title,
        department_name="Engineering Workshop", expected_delivery_date=organisation_today() + timedelta(days=2),
        delivery_address="Store", terms="On delivery", total="30.00", generated_by=owner,
        delivery_status=PurchaseOrder.DeliveryStatus.SENT if dispatched else PurchaseOrder.DeliveryStatus.PENDING,
        dispatched_at=now if dispatched else None, dispatched_by=owner if dispatched else None,
        acknowledged_at=now if acknowledged else None, acknowledged_by=owner if acknowledged else None,
        disputed_at=now if disputed else None, disputed_by=owner if disputed else None,
        lines=[
            {
                **purchase_order_line_key(item), "name": item.custom_name, "unit": item.unit,
                "details": "", "quantity": item.quantity, "unit_price": "10.00",
                "total": str(item.quantity * 10),
            }
            for item in items
        ],
    )


def create_receipt(order, manager, *, number, quantities, verified=True, received_at=None):
    receipt = GoodsReceipt.objects.create(
        purchase_order=order, received_by=manager, number=number, delivery_type=GoodsReceipt.DeliveryType.PARTIAL,
        status=GoodsReceipt.Status.VERIFIED if verified else GoodsReceipt.Status.DRAFT,
        received_at=received_at or timezone.now(),
        verified_by=manager if verified else None, verified_at=timezone.now() if verified else None,
    )
    for line, quantity in zip(order.lines, quantities):
        GoodsReceiptLine.objects.create(
            receipt=receipt, po_line_key=purchase_order_line_key(line["requisition_item"]),
            item_name=line["name"], unit=line["unit"], ordered_qty=line["quantity"],
            previously_received_qty=0, received_qty=quantity, accepted_qty=0, rejected_qty=quantity,
        )
    return receipt


class PurchaseOrderIntakeTests(APITestCase):
    def setUp(self):
        self.manager = create_role_user("intake-store", "Store Manager")
        self.procurement = create_role_user("intake-procurement", "Procurement Officer")
        self.supplier = Supplier.objects.create(name="Intake Supplies", email="intake@example.test", status="ACTIVE")
        self.order = create_order(self.procurement, self.supplier)
        self.url = reverse("stores-purchase-order-list")
        self.client.force_authenticate(self.manager)

    def detail(self, order):
        return self.client.get(reverse("stores-purchase-order-detail", args=[order.pk]))

    def test_str_01_list_only_eligible_purchase_orders_newest_first(self):
        acknowledged = create_order(self.procurement, self.supplier, acknowledged=True)
        create_order(self.procurement, self.supplier, dispatched=False)
        create_order(self.procurement, self.supplier, disputed=True)
        fully_received = create_order(self.procurement, self.supplier)
        create_receipt(fully_received, self.manager, number="GRN-complete", quantities=(6, 3))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.data["results"]], [acknowledged.pk, self.order.pk])
        detail = self.detail(fully_received)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["outstanding_qty"], 0)
        self.assertEqual(detail.data["lines"][0]["raw_outstanding_qty"], -1)

    def test_str_01_search_matches_number_supplier_requisition_and_department(self):
        for query in (
            self.order.reference.lower(), "intake supp", f"REQ-{self.order.requisition_id:04d}", "workshop",
        ):
            with self.subTest(query=query):
                response = self.client.get(self.url, {"q": query})
                self.assertEqual(response.data["count"], 1)
                self.assertEqual(response.data["results"][0]["id"], self.order.pk)
        self.assertEqual(self.client.get(self.url, {"q": "unmatched"}).data["count"], 0)

    def test_shared_acknowledged_service_order_is_visible_without_goods_to_receive(self):
        order = create_order(self.procurement, self.supplier)
        order.requisition.request_type = Requisition.RequestType.SERVICES
        order.requisition.save(update_fields=["request_type"])
        order.distribution_recipient_ids = [self.manager.pk]
        order.save(update_fields=["distribution_recipient_ids"])

        self.assertEqual(self.client.get(self.url, {"q": order.reference}).data["count"], 0)
        order.acknowledged_at = timezone.now()
        order.save(update_fields=["acknowledged_at"])

        response = self.client.get(self.url, {"q": order.reference})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        row = response.data["results"][0]
        self.assertEqual(row["status"], "ACKNOWLEDGED")
        self.assertEqual(row["outstanding_qty"], 0)
        self.assertFalse(self.detail(order).data["receivable"])

        self.client.force_authenticate(create_role_user("other-store", "Store Manager"))
        self.assertEqual(self.client.get(self.url, {"q": order.reference}).data["count"], 0)

    def test_str_01_list_paginates_eligible_orders(self):
        newest = create_order(self.procurement, self.supplier)
        with patch.object(StorePurchaseOrderListView.pagination_class, "page_size", 1):
            page_one = self.client.get(self.url)
            page_two = self.client.get(self.url, {"page": 2})
        self.assertEqual(page_one.data["count"], 2)
        self.assertIsNotNone(page_one.data["next"])
        self.assertEqual([row["id"] for row in page_one.data["results"]], [newest.pk])
        self.assertEqual([row["id"] for row in page_two.data["results"]], [self.order.pk])

    def test_str_01_line_progress_counts_only_verified_receipts(self):
        create_receipt(self.order, self.manager, number="GRN-verified", quantities=(2, 1))
        create_receipt(self.order, self.manager, number="GRN-draft", quantities=(3, 2), verified=False)
        response = self.detail(self.order)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["outstanding_qty"], 5)
        self.assertEqual(
            [(row["ordered_qty"], row["received_qty"], row["outstanding_qty"]) for row in response.data["lines"]],
            [(5, 2, 3), (3, 1, 2)],
        )

    def test_str_01_undispatched_order_detail_is_not_found(self):
        order = create_order(self.procurement, self.supplier, dispatched=False)
        self.assertEqual(self.detail(order).status_code, 404)

    def test_str_01_intake_routes_reject_anonymous_and_wrong_roles(self):
        external = create_role_user("intake-supplier", "Supplier")
        SupplierAccount.objects.create(user=external, supplier=self.supplier)
        plain = User.objects.create_user(username="intake-plain")
        self.procurement.is_staff = True
        self.procurement.save(update_fields=["is_staff"])
        for actor in (None, external, plain, self.procurement):
            self.client.force_authenticate(actor)
            expected = (401, 403) if actor is None else (403,)
            with self.subTest(actor=actor):
                self.assertIn(self.client.get(self.url).status_code, expected)
                self.assertIn(self.detail(self.order).status_code, expected)
