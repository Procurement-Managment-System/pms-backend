import logging
from hashlib import sha256
from time import time
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.contrib.auth import logout
from django.core.cache import cache
from django.http import JsonResponse
from django.utils.cache import add_never_cache_headers
from django.utils.deprecation import MiddlewareMixin

from .models import AuthIdentity
from .grants import has_permission_claim, has_role_claim, remember_assignment_grants
from .oauth import oauth
from .organisation_assignments import (
    clear_auth_organisation_assignments,
    sync_auth_organisation_assignments,
    sync_auth_shop_assignments,
)
from .organisation_directory import sync_auth_organisation_directory_if_changed

logger = logging.getLogger(__name__)

SSO_SESSION_KEY = "greenhill_sso"
RECHECK_SECONDS = 60
TIMEOUT_BACKOFF_SECONDS = 3


def describe_auth_failure(error):
    """Name the failing Auth endpoint and status without logging codes or tokens."""
    name = type(error).__name__
    response = getattr(error, "response", None)
    if response is None:
        return name
    return f"{name}: HTTP {response.status_code} from {urlsplit(response.url or '').path}"


def fetch_greenhill_userinfo(access_token, registry):
    metadata = registry.greenhill.load_server_metadata()
    return requests.get(
        metadata["userinfo_endpoint"],
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=5,
        allow_redirects=False,
    )


def google_picture_from_claims(claims):
    """Accept only the explicit Google photo of the verified Auth subject."""
    value = claims.get("google_picture")
    if claims.get("email_verified") is not True or not isinstance(value, str) or len(value) > 2048:
        return ""
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (url.scheme == "https" and (host == "googleusercontent.com" or host.endswith(".googleusercontent.com"))
                and not url.username and not url.password and url.port in (None, 443)):
            return value
    except ValueError:
        pass
    return ""


def has_pms_access(claims):
    systems = claims.get("authorized_systems")
    return isinstance(systems, list) and any(
        isinstance(system, str) and system.casefold() == "pms" for system in systems
    )


def is_supplier_password_user(user):
    from .grants import is_supplier_account

    return is_supplier_account(user)


class GreenHillSessionMiddleware(MiddlewareMixin):
    """Keep PMS API access tied to a live GreenHill grant or a supplier account."""

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = request.resolver_match
        if match.namespace == "shared_auth" or match.url_name in {"auth-logout", "greenhill-sso-callback"}:
            return None

        sso = request.session.get(SSO_SESSION_KEY)
        if sso is None:
            if (
                settings.PMS_SSO_ENABLED
                and request.path_info.startswith(("/api/", "/admin/dashboard/"))
                and request.user.is_authenticated
                and not is_supplier_password_user(request.user)
            ):
                logout(request)
            return None

        if (
            not settings.PMS_SSO_ENABLED
            or not request.user.is_authenticated
            or sso["issuer"] != settings.OIDC_ISSUER
            or not AuthIdentity.objects.filter(
                user=request.user, issuer=sso["issuer"], subject=sso["subject"],
            ).exists()
        ):
            logout(request)
            return None

        now = time()
        if now - sso["checked_at"] < RECHECK_SECONDS:
            return None

        # Only suppress repeat failures. A cached entry never authorizes a request.
        session_digest = sha256(request.session.session_key.encode()).hexdigest()
        backoff_key = f"userinfo-timeout:{session_digest}"
        if cache.get(backoff_key):
            return self._unavailable()

        try:
            metadata = oauth.greenhill.load_server_metadata()
            response = requests.get(
                metadata["userinfo_endpoint"],
                headers={"Authorization": f'Bearer {sso["access_token"]}'},
                timeout=5,
                allow_redirects=False,
            )
            if response.status_code in (401, 403):
                remember_assignment_grants(issuer=sso["issuer"], subject=sso["subject"], claims={})
                clear_auth_organisation_assignments(request.user)
                logout(request)
                return None
            if response.status_code != 200:
                logger.warning("GreenHill session recheck failed (HTTP %s from UserInfo)", response.status_code)
                return self._unavailable()
            claims = response.json()
            if not isinstance(claims, dict):
                return self._unavailable()
        except (requests.RequestException, KeyError, ValueError) as error:
            if isinstance(error, requests.Timeout):
                cache.set(backoff_key, True, TIMEOUT_BACKOFF_SECONDS)
            logger.warning("GreenHill session recheck failed (%s)", describe_auth_failure(error))
            return self._unavailable()

        if (
            claims.get("sub") != sso["subject"]
            or not has_pms_access(claims)
            or not has_permission_claim(claims)
            or not has_role_claim(claims)
            or claims.get("email_verified") is not True
        ):
            remember_assignment_grants(issuer=sso["issuer"], subject=sso["subject"], claims={})
            clear_auth_organisation_assignments(request.user)
            logout(request)
        else:
            remember_assignment_grants(issuer=sso["issuer"], subject=sso["subject"], claims=claims)
            sync_auth_organisation_directory_if_changed(claims)
            sync_auth_organisation_assignments(request.user, claims)
            sync_auth_shop_assignments(request.user, claims)
            request.session[SSO_SESSION_KEY] = {**sso, "checked_at": now, "google_picture": google_picture_from_claims(claims)}
        return None

    @staticmethod
    def _unavailable():
        response = JsonResponse(
            {"detail": "GreenHill sign-in could not be verified right now. Try again shortly."},
            status=503,
        )
        add_never_cache_headers(response)
        return response
