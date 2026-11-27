from django.conf import settings
from django.core.mail.backends.smtp import EmailBackend
from django.utils.module_loading import import_string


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
