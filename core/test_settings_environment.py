"""P4(b, c, d): settings read from the environment keep today's defaults."""

import json
import os
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase

BASE_DIR = Path(__file__).resolve().parent.parent
VARIABLES = (
    "SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE", "SESSION_COOKIE_SAMESITE", "CSRF_COOKIE_SAMESITE",
    "SECURE_PROXY_SSL_HEADER", "USE_X_FORWARDED_HOST", "SECURE_HSTS_SECONDS", "SECURE_SSL_REDIRECT",
    "CACHE_BACKEND", "CACHE_LOCATION", "LOGIN_THROTTLE_RATE", "LOG_LEVEL", "DJANGO_LOG_LEVEL",
    "EMAIL_BACKEND", "EMAIL_HOST_USER", "EMAIL_HOST_PASSWORD",
)
# python-decouple also reads the developer's .env file, so a variable that is
# set there would leak into these "not set" checks. Hide the tested names.
HIDE_LOCAL_ENV = """
import json as _json, decouple
from pathlib import Path as _Path
_env_file = _Path.cwd() / ".env"
if _env_file.exists():
    _repository = decouple.RepositoryEnv(str(_env_file))
    for _name in _json.loads(%r):
        _repository.data.pop(_name, None)
else:
    _repository = decouple.RepositoryEmpty()
decouple.config = decouple.Config(_repository)
""" % json.dumps(VARIABLES)
PROBE = HIDE_LOCAL_ENV + """
import json, django
django.setup()
from django.conf import settings as s
print(json.dumps({
    "SESSION_COOKIE_SECURE": s.SESSION_COOKIE_SECURE, "CSRF_COOKIE_SECURE": s.CSRF_COOKIE_SECURE,
    "SESSION_COOKIE_SAMESITE": s.SESSION_COOKIE_SAMESITE, "CSRF_COOKIE_SAMESITE": s.CSRF_COOKIE_SAMESITE,
    "SECURE_PROXY_SSL_HEADER": s.SECURE_PROXY_SSL_HEADER, "USE_X_FORWARDED_HOST": s.USE_X_FORWARDED_HOST,
    "SECURE_HSTS_SECONDS": s.SECURE_HSTS_SECONDS, "SECURE_SSL_REDIRECT": s.SECURE_SSL_REDIRECT,
    "CSRF_TRUSTED_ORIGINS": s.CSRF_TRUSTED_ORIGINS, "CORS_ALLOWED_ORIGINS": s.CORS_ALLOWED_ORIGINS,
    "CORS_ALLOW_CREDENTIALS": s.CORS_ALLOW_CREDENTIALS, "CACHES": s.CACHES,
    "LOGIN_THROTTLE_RATE": s.LOGIN_THROTTLE_RATE, "EMAIL_BACKEND": s.EMAIL_BACKEND,
    "PMS_SSO_ENABLED": s.PMS_SSO_ENABLED,
    "ROOT_LEVEL": s.LOGGING["root"]["level"],
    "DJANGO_LEVEL": s.LOGGING["loggers"]["django"]["level"],
    "HANDLERS": sorted(s.LOGGING["handlers"]),
}))
"""


def load_settings(*, testing=False, **overrides):
    environment = {key: value for key, value in os.environ.items() if key not in VARIABLES}
    environment.update({
        "DJANGO_SETTINGS_MODULE": "core.settings", "DATABASE_URL": "", "SECRET_KEY": "p4-settings-probe",
        "ALLOWED_HOSTS": "localhost", "CORS_ALLOWED_ORIGINS": "https://app.example.test", "CSRF_TRUSTED_ORIGINS": "",
    })
    environment.update(overrides)
    args = [sys.executable, "-c", PROBE]
    if testing:
        args.append("test")
    result = subprocess.run(
        args, cwd=BASE_DIR, env=environment, capture_output=True, text=True, timeout=120,
    )
    if result.returncode:
        raise AssertionError(result.stderr[-2000:])
    return json.loads(result.stdout.strip().splitlines()[-1])


class P4SettingsDefaultTests(SimpleTestCase):
    def test_test_command_ignores_the_runtime_sso_flag(self):
        values = load_settings(
            testing=True, DEBUG="True", PMS_SSO_ENABLED="True",
            OIDC_CLIENT_ID="", OIDC_CLIENT_SECRET="",
        )
        self.assertIs(values["PMS_SSO_ENABLED"], False)

    def test_p4_production_defaults_are_unchanged(self):
        values = load_settings(DEBUG="False")
        self.assertIs(values["SESSION_COOKIE_SECURE"], True)
        self.assertIs(values["CSRF_COOKIE_SECURE"], True)
        self.assertEqual(values["SESSION_COOKIE_SAMESITE"], "None")
        self.assertEqual(values["CSRF_COOKIE_SAMESITE"], "None")
        self.assertEqual(values["SECURE_PROXY_SSL_HEADER"], ["HTTP_X_FORWARDED_PROTO", "https"])
        self.assertIs(values["USE_X_FORWARDED_HOST"], False)
        self.assertEqual(values["SECURE_HSTS_SECONDS"], 0)
        self.assertIs(values["SECURE_SSL_REDIRECT"], False)
        self.assertEqual(values["CSRF_TRUSTED_ORIGINS"], ["https://app.example.test"])
        self.assertEqual(values["CORS_ALLOWED_ORIGINS"], ["https://app.example.test"])
        self.assertIs(values["CORS_ALLOW_CREDENTIALS"], True)
        self.assertEqual(values["CACHES"]["default"]["BACKEND"], "django.core.cache.backends.locmem.LocMemCache")
        self.assertEqual(values["LOGIN_THROTTLE_RATE"], "10/m")
        self.assertEqual(values["HANDLERS"], ["console"])

    def test_p4_debug_defaults_are_unchanged(self):
        values = load_settings(DEBUG="True")
        self.assertIs(values["SESSION_COOKIE_SECURE"], False)
        self.assertIs(values["CSRF_COOKIE_SECURE"], False)
        self.assertEqual(values["SESSION_COOKIE_SAMESITE"], "Lax")
        self.assertIsNone(values["SECURE_PROXY_SSL_HEADER"])

    def test_p4_environment_overrides_every_security_setting(self):
        values = load_settings(
            DEBUG="False", SESSION_COOKIE_SECURE="False", CSRF_COOKIE_SECURE="False",
            SESSION_COOKIE_SAMESITE="Lax", CSRF_COOKIE_SAMESITE="Strict", SECURE_PROXY_SSL_HEADER="",
            USE_X_FORWARDED_HOST="True", SECURE_HSTS_SECONDS="31536000", SECURE_SSL_REDIRECT="True",
            CACHE_BACKEND="django.core.cache.backends.db.DatabaseCache", CACHE_LOCATION="pms_cache",
            LOGIN_THROTTLE_RATE="5/h", LOG_LEVEL="info", DJANGO_LOG_LEVEL="warning",
        )
        self.assertIs(values["SESSION_COOKIE_SECURE"], False)
        self.assertIs(values["CSRF_COOKIE_SECURE"], False)
        self.assertEqual(values["SESSION_COOKIE_SAMESITE"], "Lax")
        self.assertEqual(values["CSRF_COOKIE_SAMESITE"], "Strict")
        self.assertIsNone(values["SECURE_PROXY_SSL_HEADER"])
        self.assertIs(values["USE_X_FORWARDED_HOST"], True)
        self.assertEqual(values["SECURE_HSTS_SECONDS"], 31536000)
        self.assertIs(values["SECURE_SSL_REDIRECT"], True)
        self.assertEqual(values["CACHES"]["default"], {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache", "LOCATION": "pms_cache",
        })
        self.assertEqual(values["LOGIN_THROTTLE_RATE"], "5/h")
        self.assertEqual((values["ROOT_LEVEL"], values["DJANGO_LEVEL"]), ("INFO", "WARNING"))

    def test_p4_log_level_defaults(self):
        values = load_settings(DEBUG="False")
        self.assertEqual((values["ROOT_LEVEL"], values["DJANGO_LEVEL"]), ("WARNING", "ERROR"))

    def test_email_backend_defaults_to_console_without_smtp_credentials(self):
        values = load_settings(DEBUG="False", EMAIL_HOST_USER="", EMAIL_HOST_PASSWORD="")
        self.assertEqual(
            values["EMAIL_BACKEND"], "django.core.mail.backends.console.EmailBackend"
        )

    def test_email_backend_uses_smtp_when_credentials_are_set(self):
        values = load_settings(
            DEBUG="False",
            EMAIL_HOST_USER="sender@example.test",
            EMAIL_HOST_PASSWORD="private-value",
        )
        self.assertEqual(
            values["EMAIL_BACKEND"], "django.core.mail.backends.smtp.EmailBackend"
        )

    def test_explicit_email_backend_overrides_credential_detection(self):
        values = load_settings(
            DEBUG="False",
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            EMAIL_HOST_USER="sender@example.test",
            EMAIL_HOST_PASSWORD="private-value",
        )
        self.assertEqual(
            values["EMAIL_BACKEND"], "django.core.mail.backends.locmem.EmailBackend"
        )
