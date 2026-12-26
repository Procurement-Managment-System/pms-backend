from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from .organisation_directory import sync_auth_organisation_directory_if_changed


@override_settings(
    OIDC_ISSUER="https://auth.example.test",
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "directory-cache-tests"}},
)
class DirectorySyncCacheTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def claims(self, school_name="Kibuli"):
        return {"organization_directory": {
            "campuses": [], "schools": [{"id": 1, "name": school_name}], "departments": [],
        }}

    @patch("shared_auth.organisation_directory.sync_auth_organisation_directory", return_value=True)
    def test_identical_snapshot_reused_but_changed_snapshot_synced(self, sync):
        self.assertTrue(sync_auth_organisation_directory_if_changed(self.claims()))
        self.assertTrue(sync_auth_organisation_directory_if_changed(self.claims()))
        sync.assert_called_once()
        self.assertTrue(sync_auth_organisation_directory_if_changed(self.claims("Buwaate")))
        self.assertEqual(sync.call_count, 2)
        self.assertTrue(sync_auth_organisation_directory_if_changed(self.claims()))
        self.assertEqual(sync.call_count, 3)

    @patch("shared_auth.organisation_directory.sync_auth_organisation_directory", side_effect=[False, True])
    def test_failed_sync_is_never_cached(self, sync):
        self.assertFalse(sync_auth_organisation_directory_if_changed(self.claims()))
        self.assertTrue(sync_auth_organisation_directory_if_changed(self.claims()))
        self.assertEqual(sync.call_count, 2)

    @patch("shared_auth.organisation_directory.cache.get", side_effect=RuntimeError("offline"))
    @patch("shared_auth.organisation_directory.sync_auth_organisation_directory", return_value=True)
    def test_cache_failure_preserves_normal_sync(self, sync, get):
        self.assertTrue(sync_auth_organisation_directory_if_changed(self.claims()))
        sync.assert_called_once()
