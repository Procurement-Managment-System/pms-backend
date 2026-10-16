from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from audit.models import AuditLog
from catalogue.models import CatalogueItem
from departments.models import Department
from notifications.models import Notification
from requisitions.models import Requisition, RequisitionItem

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

        self.head = make_user("depthead")
        self.department = Department.objects.create(
            name="Science", code="SCI", head=self.head
        )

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
            "department": self.department.id,
            "request_type": "goods",
            "items": [{"catalogue_item": self.goods_item.id, "quantity": 5}],
        }
        data.update(overrides)
        return data

    def make_requisition(self, user=None, with_items=True):
        requisition = Requisition.objects.create(
            requester=user or self.user,
            department=self.department,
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

    def test_rejects_missing_department(self):
        data = self.payload()
        del data["department"]
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("department", response.data)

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


class SubmitRequisitionTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        # Remove any seeded levels so the levels below are the only ones.
        ApprovalLevel.objects.all().delete()
        self.level_two = ApprovalLevel.objects.create(
            name="Finance", order=2, role="Finance"
        )
        self.level_one = ApprovalLevel.objects.create(
            name="Budget Holder", order=1, role="Budget Holder"
        )

    def test_submit_sends_to_first_approval_level(self):
        mine = self.make_requisition()
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "SUBMITTED")
        self.assertEqual(response.data["current_level"], self.level_one.id)
        self.assertEqual(response.data["current_level_name"], "Budget Holder")

    def test_submit_skips_inactive_levels(self):
        self.level_one.is_active = False
        self.level_one.save()
        mine = self.make_requisition()
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.data["current_level"], self.level_two.id)

    def test_submit_works_when_no_levels_exist(self):
        ApprovalLevel.objects.all().delete()
        mine = self.make_requisition()
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["current_level"])

    def test_submit_services_requisition(self):
        mine = Requisition.objects.create(
            requester=self.user,
            department=self.department,
            title="Cleaning contract",
            request_type=Requisition.RequestType.SERVICES,
        )
        RequisitionItem.objects.create(
            requisition=mine, catalogue_item=self.services_item, quantity=1
        )
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "SUBMITTED")

    def test_cannot_submit_twice(self):
        mine = self.make_requisition()
        self.client.post(f"{BASE}{mine.id}/submit/")
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)

    def test_cannot_submit_without_items(self):
        mine = self.make_requisition(with_items=False)
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)

    def test_cannot_submit_someone_elses_requisition(self):
        theirs = self.make_requisition(user=self.other_user)
        response = self.client.post(f"{BASE}{theirs.id}/submit/")
        self.assertEqual(response.status_code, 404)


class EmergencyTests(RequisitionTestBase):
    def test_emergency_requires_justification(self):
        response = self.client.post(
            BASE, self.payload(is_emergency=True), format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("emergency_justification", response.data)

    def test_emergency_with_justification_is_created(self):
        response = self.client.post(
            BASE,
            self.payload(is_emergency=True, emergency_justification="Generator broke"),
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["is_emergency"])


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


class NotificationTests(RequisitionTestBase):
    def test_submit_notifies_requester(self):
        mine = self.make_requisition()
        self.client.post(f"{BASE}{mine.id}/submit/")
        notifications = Notification.objects.filter(recipient=self.user)
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(notifications.first().related_type, "requisitions.Requisition")
        self.assertEqual(notifications.first().related_id, str(mine.id))

    def test_failed_submit_sends_no_notification(self):
        mine = self.make_requisition(with_items=False)
        self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(Notification.objects.count(), 0)


class ApproverRoutingTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        # Remove any seeded levels so the level below is the only one.
        ApprovalLevel.objects.all().delete()
        ApprovalLevel.objects.create(
            name="Budget Holder", order=1, role="Budget Holder"
        )
        self.admin = make_user("admin")
        self.admin.is_staff = True
        self.admin.save()

    def approval_requests_for(self, user):
        return Notification.objects.filter(recipient=user, event="approval_request")

    def test_department_head_is_notified(self):
        mine = self.make_requisition()
        self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(self.approval_requests_for(self.head).count(), 1)
        self.assertEqual(self.approval_requests_for(self.admin).count(), 0)

    def test_head_cannot_approve_own_requisition(self):
        self.client.force_authenticate(self.head)
        mine = self.make_requisition(user=self.head)
        self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(self.approval_requests_for(self.head).count(), 0)
        self.assertEqual(self.approval_requests_for(self.admin).count(), 1)

    def test_no_head_falls_back_to_admin(self):
        self.department.head = None
        self.department.save()
        mine = self.make_requisition()
        self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(self.approval_requests_for(self.admin).count(), 1)