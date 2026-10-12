from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

# Create your tests here.
User = get_user_model()
URL = "/api/admin/dashboard/summary/"


class AdminDashboardTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="staff", password="pass12345")

    def test_anonymous_is_rejected(self):
        self.assertIn(self.client.get(URL).status_code, (401, 403))

    def test_non_admin_is_forbidden(self):
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get(URL).status_code, 403)

    def test_admin_sees_all_sections(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        for section in ("users", "requests", "suppliers", "alerts", "recent_activity"):
            self.assertIn(section, response.data)
        self.assertEqual(response.data["users"]["total"], 2)

    def test_unbuilt_sections_are_flagged_not_broken(self):
        self.client.force_authenticate(self.admin)
        data = self.client.get(URL).data
        self.assertFalse(data["suppliers"]["available"])
        self.assertEqual(data["suppliers"]["total"], 0)