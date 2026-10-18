from types import SimpleNamespace

from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase, override_settings

from core.permissions import IsAdminOrReadOnly, IsSystemAdmin as ConfigurationAccess
from dashboard.permissions import CanViewWorkspace, IsSystemAdmin


class WorkspaceAccessTests(SimpleTestCase):
    def setUp(self):
        self.request = SimpleNamespace(user=AnonymousUser(), method="GET")

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_workspace_and_configuration_open_but_role_assignment_protected(self):
        self.assertTrue(CanViewWorkspace().has_permission(self.request, None))
        self.assertTrue(ConfigurationAccess().has_permission(self.request, None))
        self.request.method = "POST"
        self.assertTrue(IsAdminOrReadOnly().has_permission(self.request, None))
        self.assertFalse(IsSystemAdmin().has_permission(self.request, None))

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_switch_restores_anonymous_denial(self):
        for permission in (CanViewWorkspace, ConfigurationAccess, IsAdminOrReadOnly):
            self.assertFalse(permission().has_permission(self.request, None))
