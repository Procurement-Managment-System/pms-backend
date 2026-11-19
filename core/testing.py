import unittest
from tempfile import TemporaryDirectory

from django.conf import settings
from django.test import override_settings


class TemporaryMediaMixin:
    """Give each test class an isolated upload directory, including workers."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        media = TemporaryDirectory(prefix="pms-test-uploads-")
        cls.addClassCleanup(media.cleanup)
        # Class cleanups run in reverse order: restore storage before removing
        # the directory, even if setup or a test fails.
        cls.enterClassContext(override_settings(MEDIA_ROOT=media.name))


# Access-control tests only make sense when authentication is on.
# They are skipped while DEFAULT_AUTHENTICATION_CLASSES is empty and run
# again automatically once authentication classes are configured.
requires_auth = unittest.skipIf(
    not settings.REST_FRAMEWORK.get("DEFAULT_AUTHENTICATION_CLASSES"),
    "Authentication is switched off for now; this runs again when it is back.",
)
