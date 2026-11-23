"""Test helpers for audit rows. Rows are created at a time, never edited."""

from unittest.mock import patch

from .models import AuditLog


def create_audit_log_at(instant, **fields):
    """Create an audit row whose ``created_at`` is ``instant``.

    ``created_at`` uses ``auto_now_add``, so the clock is set for the insert
    instead of updating the row afterwards.
    """
    with patch("django.utils.timezone.now", return_value=instant):
        return AuditLog.objects.create(**fields)
