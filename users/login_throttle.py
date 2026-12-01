"""Per client address and username limit on sign-in attempts."""

import hashlib
import time

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured

PERIODS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
THROTTLED_MESSAGE = "Too many sign-in attempts. Wait a minute and try again."


def parse_rate(rate):
    """"10/m" → (10, 60), the same shape DRF rates use."""
    try:
        count, period = str(rate).split("/")
        count = int(count)
        seconds = PERIODS[period.strip()[0].lower()]
    except (ValueError, KeyError, IndexError) as exc:
        raise ImproperlyConfigured('LOGIN_THROTTLE_RATE must look like "10/m".') from exc
    if count < 1:
        raise ImproperlyConfigured("LOGIN_THROTTLE_RATE must allow at least one attempt.")
    return count, seconds


def _key(request, username):
    address = request.META.get("REMOTE_ADDR", "")
    # Hash so neither the username nor the address is written to the cache key.
    digest = hashlib.sha256(f"{address}|{username.strip().casefold()}".encode()).hexdigest()
    return f"login-throttle:{digest}"


def check_login_attempt(request, username):
    """Record one attempt. Return the seconds to wait when over the limit, else None."""
    limit, window = parse_rate(settings.LOGIN_THROTTLE_RATE)
    key = _key(request, username)
    now = time.time()
    history = [moment for moment in cache.get(key, []) if moment > now - window]
    if len(history) >= limit:
        return max(1, int(history[0] + window - now) + 1)
    history.append(now)
    cache.set(key, history, window)
    return None
