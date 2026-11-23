"""P2(a): running bootstrap_cfo twice changes nothing."""

from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.forms.models import model_to_dict
from django.test import TestCase

User = get_user_model()
ENV = {
    "CFO_BOOTSTRAP_USERNAME": "p2-cfo",
    "CFO_BOOTSTRAP_EMAIL": "p2-cfo@example.test",
    "CFO_BOOTSTRAP_NAME": "Pat Finance",
    "CFO_BOOTSTRAP_PASSWORD": "P2-Bootstrap-Strong-91!",
}


def state():
    users = [model_to_dict(user, exclude=["groups", "user_permissions"]) for user in User.objects.order_by("id")]
    memberships = sorted(User.groups.through.objects.values_list("user_id", "group_id"))
    return users, memberships, sorted(Group.objects.values_list("name", flat=True))


class P2BootstrapCfoTwiceTests(TestCase):
    def run_bootstrap(self, environment):
        output = StringIO()
        with patch.dict("os.environ", environment):
            call_command("bootstrap_cfo", from_env=True, stdout=output)
        return output.getvalue()

    def test_p2_second_run_changes_nothing_even_with_new_values(self):
        self.run_bootstrap(ENV)
        before = state()
        changed = {**ENV, "CFO_BOOTSTRAP_EMAIL": "other@example.test", "CFO_BOOTSTRAP_NAME": "Someone Else",
                   "CFO_BOOTSTRAP_PASSWORD": "Another-Strong-Pass-92!"}
        message = self.run_bootstrap(changed)
        self.assertEqual(state(), before)
        self.assertIn("already exists", message)
        self.assertNotIn(changed["CFO_BOOTSTRAP_PASSWORD"], message)

    def test_p2_identical_second_run_changes_nothing(self):
        self.run_bootstrap(ENV)
        before = state()
        self.run_bootstrap(ENV)
        self.assertEqual(state(), before)
