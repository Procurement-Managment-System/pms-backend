from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.test import TestCase

User = get_user_model()


class BootstrapCfoTests(TestCase):
    def test_render_setup_creates_only_cfo_role_and_preserves_password_on_redeploy(self):
        output = StringIO()
        with patch.dict("os.environ", {"CFO_BOOTSTRAP_USERNAME": "render-cfo", "CFO_BOOTSTRAP_PASSWORD": "Cfo-Only-Setup-84!"}):
            call_command("bootstrap_cfo", from_env=True, stdout=output)
        user = User.objects.get(username="render-cfo")
        self.assertTrue(user.check_password("Cfo-Only-Setup-84!"))
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(list(user.groups.values_list("name", flat=True)), ["Chief Financial Officer"])
        self.assertNotIn("Cfo-Only-Setup-84!", output.getvalue())
        with patch.dict("os.environ", {"CFO_BOOTSTRAP_USERNAME": "render-cfo", "CFO_BOOTSTRAP_PASSWORD": "Different-Deploy-85!"}):
            call_command("bootstrap_cfo", from_env=True, stdout=output)
        user.refresh_from_db()
        self.assertTrue(user.check_password("Cfo-Only-Setup-84!"))
        self.assertEqual(User.objects.count(), 1)

    def test_no_environment_password_leaves_database_unchanged(self):
        with patch.dict("os.environ", {"CFO_BOOTSTRAP_PASSWORD": ""}):
            call_command("bootstrap_cfo", from_env=True, stdout=StringIO())
        self.assertFalse(User.objects.exists())

    def test_never_repurposes_an_existing_teammates_account(self):
        user = User.objects.create_user(username="existing-colleague", password="Original-Password-84!")
        with patch.dict("os.environ", {"CFO_BOOTSTRAP_USERNAME": user.username, "CFO_BOOTSTRAP_PASSWORD": "New-Password-85!"}):
            with self.assertRaises(CommandError):
                call_command("bootstrap_cfo", from_env=True, stdout=StringIO())
        user.refresh_from_db()
        self.assertTrue(user.check_password("Original-Password-84!"))
        self.assertFalse(user.groups.exists())
