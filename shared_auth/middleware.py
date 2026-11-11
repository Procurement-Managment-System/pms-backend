from datetime import timedelta
import hashlib
import logging

from django.conf import settings
from django.contrib.auth import logout
from django.utils import timezone

from .models import OAuthTokenSession
from .token_store import refresh_if_needed

logger = logging.getLogger(__name__)


class BFFSessionLifetimeMiddleware:
    """Apply the configured idle and absolute lifetime to BFF sessions."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if settings.PMS_BFF_SESSIONS:
            session_key = request.session.session_key
            if session_key:
                key_hash = hashlib.sha256(session_key.encode()).hexdigest()
                record = OAuthTokenSession.objects.filter(
                    session_key_hash=key_hash,
                ).first()
                if record:
                    now = timezone.now()
                    expired = (
                        now - record.last_activity_at
                        >= timedelta(seconds=settings.PMS_SESSION_IDLE_TIMEOUT)
                        or now - record.created_at
                        >= timedelta(seconds=settings.PMS_SESSION_MAX_AGE)
                    )
                    if expired:
                        record.delete()
                        logout(request)
                    else:
                        renewed = refresh_if_needed(record)
                        if renewed is not True:
                            if isinstance(renewed, tuple):
                                logger.warning(
                                    'OAuth refresh failed for PMS session (error=%s)',
                                    renewed[1],
                                )
                            record.delete()
                            logout(request)
                        else:
                            OAuthTokenSession.objects.filter(pk=record.pk).update(
                                last_activity_at=now,
                            )
        return self.get_response(request)
