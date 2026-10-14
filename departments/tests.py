"""Tests for department management and department-head assignment."""

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import AuditLog
from .models import Department

User = get_user_model()


class DepartmentAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="department-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="department-user", password="pass12345")

    def test_department_list_requires_admin(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/departments/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_can_create_department_and_code_is_normalized(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/departments/",
            {"name": "Finance", "code": " fin ", "description": "Finance team"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["code"], "FIN")
        self.assertTrue(Department.objects.filter(code="FIN").exists())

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
