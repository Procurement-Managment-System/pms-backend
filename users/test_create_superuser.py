from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

User = get_user_model()


class CreateSuperuserRoleTests(TestCase):
    def test_command_assigns_system_administrator_role(self):
        with patch.dict("os.environ", {"DJANGO_SUPERUSER_PASSWORD": "Root-Setup-84!"}):
            call_command("createsuperuser", username="root", email="root@example.test",
                         interactive=False, stdout=StringIO())
        user = User.objects.get(username="root")
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.check_password("Root-Setup-84!"))

        response = self.client.post(
            "/api/auth/login/", {"identifier": "root", "password": "Root-Setup-84!"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["roles"], ["System Administrator"])

    def test_ordinary_user_gets_no_role(self):
        user = User.objects.create_user(username="ordinary")
        self.assertFalse(user.groups.exists())
