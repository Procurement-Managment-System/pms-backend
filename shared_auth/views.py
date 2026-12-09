import logging
from urllib.parse import urlencode

from authlib.integrations.base_client.errors import OAuthError
from django.conf import settings
from django.contrib.auth import login
from django.http import Http404
from django.shortcuts import redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .models import AuthIdentity
from .oauth import oauth

logger = logging.getLogger(__name__)
SSO_SESSION_KEY = "greenhill_sso"


def _login_error(code):
    return redirect(f"{settings.FRONTEND_URL.rstrip('/')}/?{urlencode({'ssoError': code})}")


def _enabled():
    if not settings.PMS_SSO_ENABLED:
        raise Http404
    return all((
        settings.OIDC_ISSUER,
        settings.OIDC_CLIENT_ID,
        settings.OIDC_CLIENT_SECRET,
        settings.OIDC_REDIRECT_URI,
    ))


def has_pms_access(claims):
    systems = claims.get("authorized_systems")
    return isinstance(systems, list) and any(
        isinstance(system, str) and system.casefold() == "pms" for system in systems
    )


@require_GET
@never_cache
def login_view(request):
    """Send the browser to GreenHill Auth with OIDC state, nonce and PKCE."""
    if not _enabled():
        return _login_error("unavailable")
    try:
        return oauth.greenhill.authorize_redirect(request, settings.OIDC_REDIRECT_URI)
    except Exception:
        logger.warning("Could not start GreenHill authorization")
        return _login_error("unavailable")


@require_GET
@never_cache
def callback_view(request):
    """Exchange the code and open a session on the existing linked PMS account."""
    if not _enabled():
        return _login_error("unavailable")

    try:
        token = oauth.greenhill.authorize_access_token(request)
    except OAuthError:
        return _login_error("verification_failed")
    except Exception:
        logger.warning("Could not complete GreenHill authorization")
        return _login_error("unavailable")

    claims = token.get("userinfo") or {}
    subject = claims.get("sub")
    if (
        claims.get("iss") != settings.OIDC_ISSUER
        or not isinstance(subject, str)
        or not subject
        or not token.get("access_token")
    ):
        return _login_error("verification_failed")
    if not has_pms_access(claims):
        return _login_error("access_denied")

    identity = (
        AuthIdentity.objects.select_related("user")
        .filter(issuer=settings.OIDC_ISSUER, subject=subject, user__is_active=True)
        .first()
    )
    if identity is None:
        return _login_error("account_not_linked")

    login(request, identity.user, backend="django.contrib.auth.backends.ModelBackend")
    request.session[SSO_SESSION_KEY] = {
        "issuer": settings.OIDC_ISSUER,
        "subject": subject,
        "access_token": token["access_token"],
    }
    return redirect(settings.FRONTEND_URL)
