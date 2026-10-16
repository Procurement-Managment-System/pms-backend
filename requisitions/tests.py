from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from audit.models import AuditLog

from catalogue.models import CatalogueItem
from requisitions.models import Requisition, RequisitionItem

# Create your tests here.
BASE = "/api/requisitions/"  # change this if your URL prefix is different


def make_user(name):
    """Create a user using whatever field your User model logs in with."""
    User = get_user_model()
    field = User.USERNAME_FIELD
    value = f"{name}@example.com" if field == "email" else name
    return User.objects.create_user(**{field: value}, password="pass12345")


class RequisitionTestBase(APITestCase):
    def setUp(self):
        self.user = make_user("angella")
        self.other_user = make_user("someone")
        self.client.force_authenticate(self.user)

        self.goods_item = CatalogueItem.objects.create(
            name="Office chair", type=CatalogueItem.ItemType.GOODS
        )
        self.services_item = CatalogueItem.objects.create(
            name="Cleaning", type=CatalogueItem.ItemType.SERVICES
        )
        self.inactive_item = CatalogueItem.objects.create(
            name="Old desk", type=CatalogueItem.ItemType.GOODS, is_active=False
        )

    def payload(self, **overrides):
        data = {
            "title": "Office chairs",
            "request_type": "goods",
            "items": [{"catalogue_item": self.goods_item.id, "quantity": 5}],
        }
        data.update(overrides)
        return data

    def make_requisition(self, user=None, with_items=True):
        requisition = Requisition.objects.create(
            requester=user or self.user,
            title="Test request",
            request_type=Requisition.RequestType.GOODS,
        )
        if with_items:
            RequisitionItem.objects.create(
                requisition=requisition, catalogue_item=self.goods_item, quantity=2
            )
        return requisition


class CreateRequisitionTests(RequisitionTestBase):
    def test_create_goods_requisition(self):
        response = self.client.post(BASE, self.payload(), format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "DRAFT")
        self.assertEqual(response.data["requester"], self.user.id)
        self.assertEqual(len(response.data["items"]), 1)

    def test_create_services_requisition(self):
        data = self.payload(
            request_type="services",
            items=[{"catalogue_item": self.services_item.id, "quantity": 1}],
        )
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 201)

    def test_goods_requisition_rejects_services_item(self):
        data = self.payload(
            items=[{"catalogue_item": self.services_item.id, "quantity": 1}]
        )
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_rejects_inactive_catalogue_item(self):
        data = self.payload(
            items=[{"catalogue_item": self.inactive_item.id, "quantity": 1}]
        )
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_rejects_empty_items(self):
        response = self.client.post(BASE, self.payload(items=[]), format="json")
        self.assertEqual(response.status_code, 400)

    def test_rejects_zero_quantity(self):
        data = self.payload(
            items=[{"catalogue_item": self.goods_item.id, "quantity": 0}]
        )
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_rejects_invalid_request_type(self):
        response = self.client.post(
            BASE, self.payload(request_type="furniture"), format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_requires_login(self):
        self.client.force_authenticate(None)
        response = self.client.post(BASE, self.payload(), format="json")
        self.assertIn(response.status_code, (401, 403))


class ListAndDetailTests(RequisitionTestBase):
    def test_list_returns_only_my_requisitions(self):
        mine = self.make_requisition()
        self.make_requisition(user=self.other_user)
        response = self.client.get(BASE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["id"] for r in response.data], [mine.id])

    def test_cannot_see_someone_elses_requisition(self):
        theirs = self.make_requisition(user=self.other_user)
        response = self.client.get(f"{BASE}{theirs.id}/")
        self.assertEqual(response.status_code, 404)

    def test_get_my_requisition(self):
        mine = self.make_requisition()
        response = self.client.get(f"{BASE}{mine.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["title"], "Test request")


class UpdateAndDeleteTests(RequisitionTestBase):
    def test_patch_title_on_draft(self):
        mine = self.make_requisition()
        response = self.client.patch(
            f"{BASE}{mine.id}/", {"title": "New title"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        mine.refresh_from_db()
        self.assertEqual(mine.title, "New title")

    def test_patch_replaces_items(self):
        mine = self.make_requisition()
        response = self.client.patch(
            f"{BASE}{mine.id}/",
            {"items": [{"catalogue_item": self.goods_item.id, "quantity": 9}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mine.items.count(), 1)
        self.assertEqual(mine.items.first().quantity, 9)

    def test_cannot_change_request_type(self):
        mine = self.make_requisition()
        response = self.client.patch(
            f"{BASE}{mine.id}/", {"request_type": "services"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_cannot_patch_after_submit(self):
        mine = self.make_requisition()
        mine.status = Requisition.Status.SUBMITTED
        mine.save()
        response = self.client.patch(
            f"{BASE}{mine.id}/", {"title": "Late edit"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_delete_draft(self):
        mine = self.make_requisition()
        response = self.client.delete(f"{BASE}{mine.id}/")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Requisition.objects.filter(id=mine.id).exists())

    def test_cannot_delete_after_submit(self):
        mine = self.make_requisition()
        mine.status = Requisition.Status.SUBMITTED
        mine.save()
        response = self.client.delete(f"{BASE}{mine.id}/")
        self.assertEqual(response.status_code, 400)
        
class AuditTests(RequisitionTestBase):
    def audit_count(self):
        return AuditLog.objects.filter(object_type="requisitions.Requisition").count()

    def test_create_is_audited(self):
        self.client.post(BASE, self.payload(), format="json")
        self.assertEqual(self.audit_count(), 1)

    def test_update_is_audited(self):
        mine = self.make_requisition()
        self.client.patch(f"{BASE}{mine.id}/", {"title": "Changed"}, format="json")
        self.assertEqual(self.audit_count(), 1)

    def test_submit_is_audited(self):
        mine = self.make_requisition()
        self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(self.audit_count(), 1)

    def test_delete_is_audited(self):
        mine = self.make_requisition()
        self.client.delete(f"{BASE}{mine.id}/")
        self.assertEqual(self.audit_count(), 1)