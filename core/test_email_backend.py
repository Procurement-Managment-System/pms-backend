from unittest.mock import patch

from django.core import mail
from django.core.mail import EmailMessage
from django.core.mail.backends.smtp import EmailBackend
from django.test import SimpleTestCase, override_settings

from core.email import LOGO_CONTENT_ID, LOGO_PATH, email_transport_configured, send_procurement_mail
from core.email_backend import BrandedSMTPEmailBackend


class BrandedEmailBackendTests(SimpleTestCase):
    @override_settings(EMAIL_REPLY_TO="help@example.test", EMAIL_FOOTER_TEXT=r"GreenHill\nProcurement")
    def test_adds_headers_and_footer_without_changing_attachments(self):
        plain = EmailMessage(body="Message")
        plain.attach("test.txt", "Attachment", "text/plain")
        html = EmailMessage(body="<p>Message</p>", reply_to=["other@example.test"])
        html.content_subtype = "html"
        backend = BrandedSMTPEmailBackend()

        with patch.object(EmailBackend, "send_messages", return_value=2) as send:
            self.assertEqual(backend.send_messages(iter([plain, html])), 2)
            backend.send_messages([plain, html])

        send.assert_called_with([plain, html])
        self.assertEqual(plain.reply_to, ["help@example.test"])
        self.assertEqual(plain.body, "Message\n\n-- \nGreenHill\nProcurement")
        self.assertEqual(plain.attachments, [("test.txt", "Attachment", "text/plain")])
        self.assertEqual(html.reply_to, ["other@example.test"])
        self.assertEqual(html.body, "<p>Message</p>")

    @override_settings(EMAIL_REPLY_TO="", EMAIL_FOOTER_TEXT="")
    def test_defaults_leave_message_unchanged(self):
        message = EmailMessage(body="Message")
        with patch.object(EmailBackend, "send_messages", return_value=1):
            BrandedSMTPEmailBackend().send_messages([message])
        self.assertEqual(message.reply_to, [])
        self.assertEqual(message.body, "Message")

    def test_transport_preserves_builtin_backend_behavior(self):
        for backend, available in (
            ("core.email_backend.BrandedSMTPEmailBackend", True),
            ("django.core.mail.backends.smtp.EmailBackend", True),
            ("django.core.mail.backends.console.EmailBackend", False),
            ("django.core.mail.backends.dummy.EmailBackend", False),
            ("django.core.mail.backends.filebased.EmailBackend", False),
            ("django.core.mail.backends.locmem.EmailBackend", True),
        ):
            with self.subTest(backend=backend), self.settings(EMAIL_BACKEND=backend):
                self.assertIs(email_transport_configured(), available)


    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_procurement_email_contains_plain_text_html_inline_logo_and_document(self):
        body = "Instructions: <check terms>"
        document = ("rfq.pdf", b"%PDF sample", "application/pdf")
        sent = send_procurement_mail(
            "Request for quotation", body, "procurement@example.test", ["supplier@example.test"],
            attachments=[document],
            branding={
                "action_url": "https://portal.example.test/?token=example&view=rfq",
                "action_label": "View RFQ",
            },
        )

        self.assertEqual(sent, 1)
        email = mail.outbox[0]
        self.assertEqual(email.body, body)
        self.assertEqual(email.attachments, [document])
        message = email.message()
        html = message.get_body(preferencelist=("html",)).get_content()
        self.assertIn("Greenhill<br>Procurement", html)
        self.assertIn("&lt;check terms&gt;", html)
        self.assertIn("?token=example&amp;view=rfq", html)
        self.assertIn(f'src="cid:{LOGO_CONTENT_ID}"', html)
        related = message.get_body(preferencelist=("related",))
        logo = list(related.iter_parts())[1]
        self.assertEqual(logo["Content-ID"], f"<{LOGO_CONTENT_ID}>")
        self.assertEqual(logo.get_content_disposition(), "inline")
        self.assertEqual(logo.get_content(), LOGO_PATH.read_bytes())
        attachment, = message.iter_attachments()
        self.assertEqual(attachment.get_filename(), document[0])
        self.assertEqual(attachment.get_content(), document[1])
