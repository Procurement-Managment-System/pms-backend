from django.conf import settings


def email_transport_configured():
    return not settings.EMAIL_BACKEND.endswith(
        ("console.EmailBackend", "dummy.EmailBackend", "filebased.EmailBackend")
    )
