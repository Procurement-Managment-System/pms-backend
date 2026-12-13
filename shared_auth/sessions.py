from time import time

import requests
from django.conf import settings
from django.contrib.auth import logout
from django.http import JsonResponse
from django.utils.cache import add_never_cache_headers
from django.utils.deprecation import MiddlewareMixin

from .models import AuthIdentity
from .grants import remember_assignment_grants
from .oauth import oauth
from .provisioning import sync_managed_roles

SSO_SESSION_KEY = "greenhill_sso"
RECHECK_SECONDS = 60


def fetch_greenhill_userinfo(access_token, registry):
    metadata = registry.greenhill.load_server_metadata()
    return requests.get(
        metadata["userinfo_endpoint"],
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=5,
        allow_redirects=False,
    )


def has_pms_access(claims):
    systems = claims.get("authorized_systems")
    return isinstance(systems, list) and any(
        isinstance(system, str) and system.casefold() == "pms" for system in systems
    )


def is_supplier_password_user(user):
    from suppliers.models import SupplierAccount

    if user.is_staff or user.is_superuser:
        return False
    groups = list(user.groups.values_list("name", flat=True))
    return (
        len(groups) == 1
        and groups[0].casefold() == "supplier"
        and SupplierAccount.objects.filter(user=user).exists()
    )


class GreenHillSessionMiddleware(MiddlewareMixin):
    """Keep PMS API access tied to a live GreenHill grant or a supplier account."""

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = request.resolver_match
        if match.namespace == "shared_auth" or match.url_name == "auth-logout":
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

        if not settings.PMS_SSO_ENABLED or not request.user.is_authenticated or sso["issuer"] != settings.OIDC_ISSUER:
            logout(request)
            return None
        identity = AuthIdentity.objects.filter(
            user=request.user, issuer=sso["issuer"], subject=sso["subject"],
        ).first()
        if identity is None:
            logout(request)
            return None

        now = time()
        if now - sso["checked_at"] < RECHECK_SECONDS:
            return None

        try:
            response = fetch_greenhill_userinfo(sso["access_token"], oauth)
            if response.status_code in (401, 403):
                sync_managed_roles(identity, {})
                remember_assignment_grants(issuer=sso["issuer"], subject=sso["subject"], claims={})
                logout(request)
                return None
            if response.status_code != 200:
                return self._unavailable()
            claims = response.json()
            if not isinstance(claims, dict):
                return self._unavailable()
        except (requests.RequestException, KeyError, ValueError):
            return self._unavailable()

        if claims.get("sub") != sso["subject"] or not has_pms_access(claims):
            sync_managed_roles(identity, {})
            remember_assignment_grants(issuer=sso["issuer"], subject=sso["subject"], claims={})
            logout(request)
        elif not sync_managed_roles(identity, claims):
            remember_assignment_grants(issuer=sso["issuer"], subject=sso["subject"], claims={})
            logout(request)
        else:
            if identity.manages_roles:
                request.user.refresh_from_db(fields=["is_staff"])
            remember_assignment_grants(issuer=sso["issuer"], subject=sso["subject"], claims=claims)
            request.session[SSO_SESSION_KEY] = {**sso, "checked_at": now}
        return None

    @staticmethod
    def _unavailable():
        response = JsonResponse(
            {"detail": "GreenHill sign-in could not be verified right now. Try again shortly."},
            status=503,
        )
        add_never_cache_headers(response)
        return response
