"""Create and update PMS's people in GreenHill Auth, from PMS's own user screens.

With GreenHill sign-in on, accounts live in Auth: a PMS System Admin who adds
or edits a user sends the change to Auth (as PMS's own OAuth client, like the
access sync in :mod:`shared_auth.access_sync`) and PMS then applies Auth's
answer straight away, exactly as the scheduled sync would. Only PMS's roles are
touched; nobody is deleted or suspended from PMS.
"""

import requests
from django.conf import settings
from django.db import transaction

from .access_sync import _apply, _grants_pms, _revoke, snapshot_url
from .provisioning import resolve_or_provision_identity
from .models import AuthIdentity


class AuthAdminError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.message = message
        self.status = status


def users_managed_by_auth():
    """Accounts are managed in GreenHill Auth whenever PMS signs people in with it."""
    return bool(settings.PMS_SSO_ENABLED)


def listed_users(queryset):
    """``queryset`` without the accounts PMS screens do not list.

    With GreenHill Auth an account is identified by its email, so one with no
    email cannot be managed from PMS and is hidden.
    """
    if users_managed_by_auth():
        return queryset.exclude(email__isnull=True).exclude(email="")
    return queryset


def _system_url(path):
    snapshot = snapshot_url()
    base = snapshot[: -len("access/")] if snapshot.endswith("/access/") else snapshot.rstrip("/") + "/"
    return f"{base}{path}"


def _call(method, path, payload=None):
    if not (settings.OIDC_ISSUER and settings.OIDC_CLIENT_ID and settings.OIDC_CLIENT_SECRET):
        raise AuthAdminError("GreenHill Auth is not configured (OIDC_ISSUER, client id and secret).", 503)
    try:
        response = requests.request(
            method, _system_url(path), json=payload, timeout=20, allow_redirects=False,
            auth=(settings.OIDC_CLIENT_ID, settings.OIDC_CLIENT_SECRET),
        )
    except requests.RequestException as error:
        raise AuthAdminError(f"GreenHill Auth could not be reached ({type(error).__name__}). Try again.", 503) from error
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code in (400, 409):
        raise AuthAdminError(str(data.get("detail") or "GreenHill Auth refused the change."), response.status_code)
    if response.status_code >= 300 or not isinstance(data, dict):
        raise AuthAdminError(f"GreenHill Auth answered HTTP {response.status_code}.")
    return data


def auth_roles():
    """PMS's roles in GreenHill Auth: ``[{id, name, description}]``."""
    roles = _call("get", "roles/").get("roles")
    if not isinstance(roles, list):
        raise AuthAdminError("GreenHill Auth did not list PMS's roles.")
    return roles


def apply_user_claims(claims):
    """Apply one person's Auth claims as the scheduled sync does; returns their PMS user."""
    issuer = settings.OIDC_ISSUER
    subject = str(claims.get("sub") or "")
    if not subject:
        raise AuthAdminError("GreenHill Auth did not identify the person.")
    with transaction.atomic():
        identity = AuthIdentity.objects.select_related("user").filter(issuer=issuer, subject=subject).first()
        if identity is None:
            if not _grants_pms(claims):
                return None
            identity = resolve_or_provision_identity(issuer=issuer, subject=subject, claims=claims)
            if identity is None:
                return None
        if _grants_pms(claims) and identity.user.is_active:
            _apply(identity, claims)
        else:
            _revoke(identity)
        return identity.user


def save_auth_user(*, email, name, role_ids, school=None):
    """Create or update the person in Auth, then in PMS. Returns ``(user, created)``."""
    payload = {"email": email, "name": name, "role_ids": role_ids}
    if school:
        payload["school"] = school
    data = _call("post", "users/", payload)
    claims = data.get("user")
    if not isinstance(claims, dict):
        raise AuthAdminError("GreenHill Auth did not return the person's access.")
    user = apply_user_claims(claims)
    if user is None:
        raise AuthAdminError(
            "Saved in GreenHill Auth, but the chosen roles do not open PMS yet. Give the person a PMS role.", 400,
        )
    return user, bool(data.get("created"))


# ---------------------------------------------------------------------------
# PMS's roles and permissions in GreenHill Auth (defaults in authorization.py)
# ---------------------------------------------------------------------------


def _with_actor(payload, actor):
    email = getattr(actor, "email", "") or ""
    return {**payload, "actor": email} if email else payload


def auth_catalogue():
    """PMS's permissions and roles as Auth stores them."""
    data = _call("get", "catalogue/")
    if not isinstance(data.get("roles"), list) or not isinstance(data.get("permissions"), list):
        raise AuthAdminError("GreenHill Auth did not return PMS's roles and permissions.")
    return data


def sync_catalogue(*, reset=False, actor=None):
    """Push the defaults in ``authorization.py`` to Auth; returns Auth's answer."""
    from .authorization import catalogue_defaults

    return _call("post", "catalogue/", _with_actor({**catalogue_defaults(), "reset": reset}, actor))


def create_auth_role(*, name, description, permissions, actor=None):
    return _call("post", "catalogue/roles/", _with_actor(
        {"name": name, "description": description, "permissions": permissions}, actor,
    ))


def set_auth_role_permissions(role_id, *, permissions, actor=None):
    return _call("post", f"catalogue/roles/{int(role_id)}/", _with_actor({"permissions": permissions}, actor))


def delete_auth_role(role_id, *, reassign_to=None, actor=None):
    from urllib.parse import urlencode

    query = {"reassign_to": int(reassign_to)} if reassign_to else {}
    email = getattr(actor, "email", "") or ""
    if email:
        query["actor"] = email
    suffix = f"?{urlencode(query)}" if query else ""
    return _call("delete", f"catalogue/roles/{int(role_id)}/{suffix}")
