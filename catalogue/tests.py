from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from .models import CatalogueItem

User = get_user_model()


class CatalogueItemModelTests(TestCase):
    def test_defaults_to_goods_and_active(self):
        item = CatalogueItem.objects.create(name="A4 Printing Paper")

        self.assertEqual(item.type, CatalogueItem.ItemType.GOODS)
        self.assertTrue(item.is_active)
        self.assertEqual(str(item), "A4 Printing Paper")

    def test_items_are_ordered_by_name(self):
        CatalogueItem.objects.create(name="Zebra Pens")
        CatalogueItem.objects.create(name="Air Conditioner Servicing")

        names = list(CatalogueItem.objects.values_list("name", flat=True))

        self.assertEqual(names, ["Air Conditioner Servicing", "Zebra Pens"])


class CatalogueItemAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="catalogue-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(
            username="catalogue-user", password="pass12345"
        )
        self.list_url = reverse("catalogue-item-list")
        self.paper = CatalogueItem.objects.create(
            name="A4 Printing Paper", type="goods", category="Stationery"
        )
        self.toner = CatalogueItem.objects.create(
            name="Toner Cartridge", type="goods", category="Stationery"
        )
        self.cleaning = CatalogueItem.objects.create(
            name="Office Cleaning", type="services", category="Cleaning"
        )
        self.retired = CatalogueItem.objects.create(
            name="Old Service", type="services", is_active=False
        )
        self.detail_url = reverse("catalogue-item-detail", args=[self.paper.pk])

    @requires_auth
    def test_anonymous_requests_are_rejected(self):
        responses = [
            self.client.get(self.list_url),
            self.client.post(self.list_url, {}, format="json"),
            self.client.get(self.detail_url),
            self.client.patch(self.detail_url, {}, format="json"),
        ]
        for response in responses:
            self.assertIn(
                response.status_code,
                (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
            )

    def test_authenticated_user_can_list_active_items(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 3)
        names = [item["name"] for item in response.data["results"]]
        self.assertEqual(names, ["A4 Printing Paper", "Office Cleaning", "Toner Cartridge"])
        self.assertNotIn("Old Service", names)

    def test_search_by_name(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"search": "toner"})

        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["name"], "Toner Cartridge")

    def test_search_by_category(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"search": "cleaning"})

        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["name"], "Office Cleaning")

    def test_filter_by_type(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"type": "services"})

        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["name"], "Office Cleaning")

    def test_filter_by_category(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"category": "Stationery"})

        self.assertEqual(response.data["count"], 2)
        self.assertEqual(
            [item["name"] for item in response.data["results"]],
            ["A4 Printing Paper", "Toner Cartridge"],
        )

    def test_type_filter_is_case_insensitive(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"type": "Goods"})

        self.assertEqual(response.data["count"], 2)

    def test_can_filter_to_inactive_items(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"is_active": "false"})

        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["name"], "Old Service")

    def test_detail_returns_item(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.detail_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], self.paper.pk)
        self.assertEqual(response.data["type_display"], "Goods")

    def test_detail_returns_404_for_unknown_item(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(reverse("catalogue-item-detail", args=[9999]))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @requires_auth
    def test_non_admin_cannot_write(self):
        self.client.force_authenticate(self.user)

        response = self.client.post(self.list_url, {"name": "New"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_can_create_item(self):
        self.client.force_authenticate(self.admin)

        response = self.client.post(
            self.list_url,
            {
                "name": "Printer Ink",
                "code": "INK-001",
                "type": "goods",
                "category": "Stationery",
                "description": "Black ink cartridge",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["name"], "Printer Ink")
        self.assertEqual(response.data["code"], "INK-001")
        self.assertEqual(response.data["type_display"], "Goods")
        self.assertTrue(CatalogueItem.objects.filter(name="Printer Ink").exists())

    def test_create_rejects_duplicate_name_case_insensitively(self):
        self.client.force_authenticate(self.admin)

        response = self.client.post(
            self.list_url, {"name": "a4 printing paper"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("name", response.data)

    def test_admin_can_retire_item_via_patch(self):
        self.client.force_authenticate(self.admin)

        response = self.client.patch(
            self.detail_url, {"is_active": False}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.paper.refresh_from_db()
        self.assertFalse(self.paper.is_active)

    def test_patch_rejects_duplicate_name(self):
        self.client.force_authenticate(self.admin)

        response = self.client.patch(
            self.detail_url, {"name": "Toner Cartridge"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("name", response.data)

    @requires_auth
    def test_non_admin_cannot_patch(self):
        self.client.force_authenticate(self.user)

        response = self.client.patch(
            self.detail_url, {"is_active": False}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

class FrontendProcurementTests(APITestCase):
    def setUp(self):
        from .models import CatalogueCategory
        self.category = CatalogueCategory.objects.create(name="Stationery", code="STAT", type="goods")
        self.item = CatalogueItem.objects.create(name="Paper", category="Stationery")
        self.client.force_authenticate(User.objects.create_user(username="procurement-admin", is_staff=True))

    def test_ui_catalogue_and_categories_return_expected_contract(self):
        response = self.client.get("/api/frontend/catalogue/")
        self.assertEqual(response.status_code, 200)
        item = response.data["results"][0]
        self.assertEqual(item["id"], str(self.item.pk))
        self.assertEqual(item["type"], "Goods")
        self.assertEqual(item["status"], "Approved")
        response = self.client.get("/api/frontend/categories/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["itemCount"], 1)
        self.assertEqual(response.data["results"][0]["status"], "Active")

    def test_category_create_rename_and_delete_preserves_item_association(self):
        url = f"/api/frontend/categories/{self.category.pk}/"
        response = self.client.patch(url, {"name": "Office supplies"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.item.refresh_from_db()
        self.assertEqual(self.item.category, "Office supplies")
        self.assertEqual(self.client.delete(url).status_code, 400)
        self.client.delete(f"/api/frontend/catalogue/{self.item.pk}/")
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_active)
        self.assertEqual(self.client.delete(url).status_code, 204)
        response = self.client.post("/api/frontend/categories/", {
            "name": "Cleaning", "code": "CLEAN", "type": "Services", "status": "Inactive",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], "Inactive")

    def test_catalogue_create_update_and_invalid_category(self):
        payload = {"name": "Pens", "category": "Stationery", "code": "PEN", "type": "Goods", "status": "Submitted to Finance"}
        response = self.client.post("/api/frontend/catalogue/", payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        url = f"/api/frontend/catalogue/{response.data['id']}/"
        response = self.client.patch(url, {"type": "Service", "code": "PEN-2"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["type"], "Service")
        self.assertEqual(response.data["code"], "PEN-2")
        response = self.client.patch(url, {"category": "Missing"}, format="json")
        self.assertEqual(response.status_code, 400)
