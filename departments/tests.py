"""Tests for department management and department-head assignment."""
from core.testing import requires_auth

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import AuditLog
from .models import Campus, CostCenter, Department

User = get_user_model()


class DepartmentAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="department-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="department-user", password="pass12345")

    @requires_auth
    def test_department_list_requires_admin(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/departments/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_can_create_department_and_code_is_normalized(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/departments/",
            {
                "name": "Finance",
                "code": " fin ",
                "campus": "Main Campus",
                "description": "Finance team",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["code"], "FIN")
        self.assertEqual(response.data["campus"], "Main Campus")
        self.assertTrue(Department.objects.filter(code="FIN").exists())

    def test_department_campus_is_returned_after_reload(self):
        department = Department.objects.create(
            name="Finance", code="FIN", campus="Main Campus"
        )
        self.client.force_authenticate(self.admin)

        response = self.client.get(f"/api/departments/{department.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["campus"], "Main Campus")

    def test_admin_can_assign_active_department_head(self):
        department = Department.objects.create(name="Finance", code="FIN")
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            f"/api/departments/{department.id}/assign-head/",
            {"user_id": self.user.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        department.refresh_from_db()
        self.assertEqual(department.head, self.user)

    def test_admin_cannot_assign_nonexistent_department_head(self):
        department = Department.objects.create(name="Finance", code="FIN")
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            f"/api/departments/{department.id}/assign-head/",
            {"user_id": 999999},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        department.refresh_from_db()
        self.assertIsNone(department.head)

    def test_delete_deactivates_department_and_records_audit(self):
        department = Department.objects.create(name="Finance", code="FIN")
        self.client.force_authenticate(self.admin)
        response = self.client.delete(f"/api/departments/{department.id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        department.refresh_from_db()
        self.assertFalse(department.is_active)
        self.assertTrue(AuditLog.objects.filter(module="departments", action="update").exists())

    def test_admin_can_create_and_update_campus_record(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/campuses/",
            {"name": "Main Campus", "code": "gh-cen-01", "region": "Central", "owner_id": self.user.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["code"], "GH-CEN-01")
        self.assertEqual(response.data["owner"]["id"], self.user.id)

        update = self.client.patch(
            f"/api/campuses/{response.data['id']}/", {"address": "Kampala"}, format="json"
        )
        self.assertEqual(update.status_code, status.HTTP_200_OK, update.data)
        self.assertEqual(update.data["address"], "Kampala")
        self.assertTrue(Campus.objects.filter(name="Main Campus", address="Kampala").exists())

    def test_admin_can_create_and_list_cost_center(self):
        department = Department.objects.create(name="Finance", code="FIN", campus="Main Campus")
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/cost-centers/",
            {"name": "Finance Operations", "code": "cc-001", "department_id": department.id,
             "campus": "Main Campus", "owner_id": self.user.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["department_id"], department.id)
        self.assertEqual(response.data["department_name"], department.name)
        self.assertEqual(response.data["owner_name"], self.user.get_username())
        self.assertTrue(CostCenter.objects.filter(code="CC-001").exists())

        listing = self.client.get("/api/cost-centers/")
        self.assertEqual(listing.status_code, status.HTTP_200_OK)
        self.assertEqual(listing.data["results"][0]["id"], response.data["id"])