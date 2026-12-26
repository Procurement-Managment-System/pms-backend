import logging
from time import time
from urllib.parse import urlencode

import requests
from authlib.integrations.base_client.errors import OAuthError
from django.conf import settings
from django.contrib.auth import login
from django.http import Http404
from django.shortcuts import redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from joserfc.errors import JoseError

from .models import AuthIdentity
from .grants import (
    assignment_permissions,
    has_permission_claim,
    has_role_claim,
    remember_assignment_grants,
    roles_for_permissions,
)
from .provisioning import resolve_or_provision_identity
from .oauth import oauth
from .organisation_assignments import (
    clear_auth_organisation_assignments,
    sync_auth_organisation_assignments,
    sync_auth_shop_assignments,
)
from .sessions import (
    SSO_SESSION_KEY,
    describe_auth_failure,
    fetch_greenhill_userinfo,
    google_picture_from_claims,
    has_pms_access,
)
from .organisation_directory import sync_auth_organisation_directory_if_changed

logger = logging.getLogger(__name__)


def _login_error(code):
    return redirect(f"{settings.FRONTEND_URL.rstrip('/')}/?{urlencode({'ssoError': code})}")


def _require_sso():
    if not settings.PMS_SSO_ENABLED:
        raise Http404


@require_GET
@never_cache
def login_view(request):
    """Send the browser to GreenHill Auth with OIDC state, nonce and PKCE."""
    _require_sso()
    try:
        return oauth.greenhill.authorize_redirect(request, settings.OIDC_REDIRECT_URI)
    except Exception:
        logger.warning("Could not start GreenHill authorization")
        return _login_error("unavailable")


@require_GET
@never_cache
def callback_view(request):
    """Exchange the code and open or provision the user's linked PMS account."""
    _require_sso()

    try:
        token = oauth.greenhill.authorize_access_token(request)
    except OAuthError as error:
        reason = error.error if error.error in {
            "access_denied", "invalid_client", "invalid_grant", "mismatching_state",
        } else "other"
        logger.warning("GreenHill callback rejected OAuth response (%s)", reason)
        return _login_error("access_denied" if error.error == "access_denied" else "verification_failed")
    except JoseError as error:
        logger.warning("GreenHill callback rejected ID token (%s)", type(error).__name__)
        return _login_error("verification_failed")
    except Exception as error:
        logger.warning("GreenHill authorization exchange failed (%s)", describe_auth_failure(error))
        return _login_error("unavailable")

    claims = token.get("userinfo") or {}
    subject = claims.get("sub")
    access_token = token.get("access_token")
    if (
        not token.get("id_token")
        or claims.get("iss") != settings.OIDC_ISSUER
        or not isinstance(subject, str)
        or not subject
        or not isinstance(access_token, str)
        or not access_token
    ):
        return _login_error("verification_failed")
    if any(key not in claims for key in ("authorized_systems", "email", "email_verified", "roles", "permissions")):
        try:
            response = fetch_greenhill_userinfo(access_token, oauth)
            if response.status_code in (401, 403):
                logger.warning("GreenHill UserInfo denied access (HTTP %s)", response.status_code)
                return _login_error("access_denied")
            if response.status_code != 200:
                logger.warning("GreenHill UserInfo returned HTTP %s", response.status_code)
                return _login_error("unavailable")
            userinfo = response.json()
        except (requests.RequestException, KeyError, ValueError) as error:
            logger.warning("GreenHill UserInfo request failed (%s)", type(error).__name__)
            return _login_error("unavailable")
        if not isinstance(userinfo, dict) or userinfo.get("sub") != subject:
            logger.warning("GreenHill UserInfo did not match the verified subject")
            return _login_error("verification_failed")
        claims = {**userinfo, **claims}
    if claims.get("email_verified") is not True:
        return _login_error("verification_failed")

    pms_access = has_pms_access(claims)
    permission_claim = has_permission_claim(claims)
    role_claim = has_role_claim(claims)
    if not (pms_access and permission_claim and role_claim):
        logger.warning(
            "GreenHill Auth grant check failed: pms_access=%s permissions=%s roles=%s",
            pms_access,
            permission_claim,
            role_claim,
        )
        # A signed but incomplete/removed PMS grant must not leave old local
        # compatibility roles or reviewer/approver eligibility behind.
        remember_assignment_grants(issuer=settings.OIDC_ISSUER, subject=subject, claims={})
        logger.warning("GreenHill callback claims did not include a complete PMS grant")
        linked = AuthIdentity.objects.filter(
            issuer=settings.OIDC_ISSUER, subject=subject,
        ).select_related("user").first()
        if linked:
            clear_auth_organisation_assignments(linked.user)
        return _login_error("access_denied")

    already_linked = AuthIdentity.objects.filter(
        issuer=settings.OIDC_ISSUER, subject=subject,
    ).exists()
    mapped_role = roles_for_permissions(
        assignment_permissions(claims), claims.get("roles", []),
    )
    if not already_linked and not mapped_role:
        logger.warning("GreenHill Auth grants contain no PMS role supported by this PMS build")
        return _login_error("access_denied")
    identity = resolve_or_provision_identity(
        issuer=settings.OIDC_ISSUER,
        subject=subject,
        claims=claims,
    )
    if identity is None:
        return _login_error("account_not_linked")
    if not identity.user.is_active:
        return _login_error("access_denied")

    # Read the same client-scoped permissions at sign-in and on session recheck.
    # Some providers return only identity claims in the ID token.
    remember_assignment_grants(issuer=identity.issuer, subject=subject, claims=claims)
    sync_auth_organisation_directory_if_changed(claims)
    sync_auth_organisation_assignments(identity.user, claims)
    sync_auth_shop_assignments(identity.user, claims)
    login(request, identity.user, backend="django.contrib.auth.backends.ModelBackend")
    request.session[SSO_SESSION_KEY] = {
        "issuer": settings.OIDC_ISSUER,
        "subject": subject,
        "access_token": access_token,
        "checked_at": time(),
        "google_picture": google_picture_from_claims(claims),
    }
    return redirect(settings.FRONTEND_URL)
