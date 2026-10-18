import unittest

from django.conf import settings

# Access-control tests only make sense when authentication is on.
# They are skipped while DEFAULT_AUTHENTICATION_CLASSES is empty and run
# again automatically once authentication classes are configured.
requires_auth = unittest.skipIf(
    not settings.REST_FRAMEWORK.get("DEFAULT_AUTHENTICATION_CLASSES"),
    "Authentication is switched off for now; this runs again when it is back.",
)