from pathlib import Path

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.mail.backends.smtp import EmailBackend
from django.template.loader import render_to_string
from django.utils.module_loading import import_string


LOGO_CONTENT_ID = "greenhill-holdings@procurement"
LOGO_PATH = Path(__file__).with_name("email_assets") / "greenhill-holdings.jpg"


def email_transport_configured():
    try:
        backend = import_string(settings.EMAIL_BACKEND)
    except ImportError:
        backend = None
    if isinstance(backend, type) and issubclass(backend, EmailBackend):
        return True
    return not settings.EMAIL_BACKEND.endswith(
        ("console.EmailBackend", "dummy.EmailBackend", "filebased.EmailBackend")
    )


class ProcurementEmail(EmailMultiAlternatives):
    """Keep the logo related to the HTML body and documents as attachments."""

    def message(self, **kwargs):
        message = super().message(**kwargs)
        html = message.get_body(preferencelist=("html",))
        if html is not None:
            html.add_related(
                LOGO_PATH.read_bytes(),
                maintype="image",
                subtype="jpeg",
                cid=f"<{LOGO_CONTENT_ID}>",
            )
        return message


def procurement_email(subject, message, from_email, recipient_list, *, branding=None, **kwargs):
    email = ProcurementEmail(subject, message, from_email, recipient_list, **kwargs)
    html = render_to_string("core/procurement_email.html", {
        "title": subject,
        "body": message,
        "logo_content_id": LOGO_CONTENT_ID,
        **(branding or {}),
    })
    email.attach_alternative(html, "text/html")
    return email


def send_procurement_mail(subject, message, from_email, recipient_list, fail_silently=False,
                          *, branding=None, attachments=()):
    email = procurement_email(
        subject, message, from_email, recipient_list, branding=branding, attachments=attachments,
    )
    return email.send(fail_silently=fail_silently)
