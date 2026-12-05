"""P4(d): the console log never contains passwords, tokens or session values."""

import io
import logging
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings

from core.logging import RedactingFormatter, redact


def configured_handler(stream):
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter(settings.LOGGING["formatters"]["redacted"]["format"]))
    return handler


class P4RedactionTests(SimpleTestCase):
    def test_p4_console_handler_uses_the_redacting_formatter(self):
        self.assertEqual(settings.LOGGING["handlers"]["console"]["class"], "logging.StreamHandler")
        self.assertEqual(settings.LOGGING["handlers"]["console"]["formatter"], "redacted")
        self.assertEqual(settings.LOGGING["formatters"]["redacted"]["()"], "core.logging.RedactingFormatter")

    def test_p4_messages_arguments_and_tracebacks_are_redacted(self):
        stream = io.StringIO()
        logger = logging.getLogger("p4.redaction")
        logger.addHandler(configured_handler(stream))
        logger.propagate = False
        self.addCleanup(setattr, logger, "propagate", True)
        logger.warning("login failed password=%s token=%s", "hunter2", "abc123")
        try:
            raise RuntimeError("smtp://mailer:SmtpPass9@mail.example.test failed; sessionid=s3ss10n")
        except RuntimeError:
            logger.exception("Email transport failed")
        output = stream.getvalue()
        for secret in ("hunter2", "abc123", "SmtpPass9", "s3ss10n"):
            self.assertNotIn(secret, output)
        self.assertIn("Email transport failed", output)
        self.assertIn("[redacted]", output)

    def test_p4_cookie_and_bearer_headers_are_redacted(self):
        text = redact("Cookie: greenhill_pms_sessionid=AAA; greenhill_pms_csrftoken=BBB Authorization: Bearer CCC")
        for secret in ("AAA", "BBB", "CCC"):
            self.assertNotIn(secret, text)

    def test_p4_ordinary_messages_are_unchanged(self):
        message = "Could not record delivery for purchase order 12"
        self.assertEqual(redact(message), message)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend", EMAIL_HOST_PASSWORD="Smtp-Secret-55")
class P4EmailFailureLoggingTests(TestCase):
    def test_p4_email_transport_failure_logs_no_credentials(self):
        stream = io.StringIO()
        logger = logging.getLogger("p4.email")
        handler = configured_handler(stream)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        self.addCleanup(setattr, logger, "propagate", logger.propagate)
        logger.propagate = False
        with patch("django.core.mail.backends.smtp.EmailBackend.open", side_effect=OSError("auth failed password=Smtp-Secret-55")):
            try:
                mail.send_mail("Subject", "Body", "from@example.test", ["to@example.test"])
            except OSError:
                logger.exception("Email transport failed")
        output = stream.getvalue()
        self.assertIn("Email transport failed", output)
        self.assertIn("[redacted]", output)
        self.assertNotIn("Smtp-Secret-55", output)
