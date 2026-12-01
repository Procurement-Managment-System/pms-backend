"""Procurement lists and details expose the same saved item estimate."""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from rest_framework.test import APITestCase

from catalogue.models import CatalogueItem
from .models import Requisition, RequisitionItem
from .serializers import RequisitionSerializer


class ProcurementEstimateTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="procurement-estimate")
        self.user.groups.add(Group.objects.get_or_create(name="Procurement Officer")[0])
        self.client.force_authenticate(self.user)
        self.request = Requisition.objects.create(
            requester=self.user, title="Medical supplies", status="APPROVED", request_type="goods",
        )
        self.item = CatalogueItem.objects.create(name="Medical gloves", type="goods")

    def add_line(self, quantity, price):
        return RequisitionItem.objects.create(
            requisition=self.request, catalogue_item=self.item,
            quantity=quantity, estimated_unit_cost=price,
        )

    def test_approved_list_and_detail_return_saved_estimate(self):
        self.add_line(3, Decimal("12000.00"))
        self.add_line(2, Decimal("3000.00"))
        listed = self.client.get("/api/requisitions/?status=APPROVED")
        self.assertEqual(listed.status_code, 200, listed.data)
        row = next(row for row in listed.data["results"] if row["id"] == self.request.pk)
        detail = self.client.get(f"/api/requisitions/{self.request.pk}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(Decimal(str(row["estimated_total"])), Decimal("42000.00"))
        self.assertEqual(row["estimated_total"], detail.data["estimated_total"])

    def test_unpriced_or_partly_priced_requests_have_no_complete_estimate(self):
        self.assertIsNone(RequisitionSerializer(self.request).data["estimated_total"])
        self.add_line(3, Decimal("12000.00"))
        self.add_line(2, None)
        self.assertIsNone(RequisitionSerializer(self.request).data["estimated_total"])

    def test_total_is_read_only(self):
        self.assertTrue(RequisitionSerializer().fields["estimated_total"].read_only)
