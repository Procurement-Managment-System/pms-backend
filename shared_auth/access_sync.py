"""Pull everyone's PMS access from GreenHill Auth, without anyone signing in.

Sign-in and the per-session recheck only refresh the person using PMS at that
moment. Approvers and reviewers are worked out from those synced roles and
placements, so PMS also has to refresh people who are not signed in: otherwise
a change made in Auth would wait for that person's next visit, and a stored
grant expires after ``ASSIGNMENT_GRANT_MAX_AGE``.

This module reads Auth's server-to-server snapshot
(``/auth/systems/pms/access/``, authenticated as the PMS OAuth client) and
applies each person's claims with the same functions sign-in uses. It runs on a
schedule (``sync_greenhill_access``, through ``run_scheduled_jobs``).
"""

import logging
from dataclasses import dataclass, field

import requests
from django.conf import settings
from django.db import transaction

from .grants import has_permission_claim, has_role_claim, remember_assignment_grants
from .models import AuthIdentity
from .organisation_assignments import (
    clear_auth_organisation_assignments,
    sync_auth_organisation_assignments,
    sync_auth_shop_assignments,
)
from .organisation_directory import sync_auth_organisation_directory
from .provisioning import resolve_or_provision_identity
from .sessions import has_pms_access

logger = logging.getLogger(__name__)


class AccessSyncError(Exception):
    """Auth could not be read; nothing was changed."""


@dataclass
class AccessSyncResult:
    refreshed: int = 0
    provisioned: int = 0
    revoked: int = 0
    failed: list = field(default_factory=list)


def snapshot_url():
    configured = getattr(settings, "GREENHILL_ACCESS_SNAPSHOT_URL", "")
    if configured:
        return configured
    base = settings.OIDC_ISSUER.rstrip("/").removesuffix("/o")
    return f"{base}/auth/systems/pms/access/"


def fetch_snapshot():
    if not (settings.OIDC_ISSUER and settings.OIDC_CLIENT_ID and settings.OIDC_CLIENT_SECRET):
        raise AccessSyncError("GreenHill Auth is not configured (OIDC_ISSUER, client id and secret).")
    try:
        response = requests.get(
            snapshot_url(),
            auth=(settings.OIDC_CLIENT_ID, settings.OIDC_CLIENT_SECRET),
            timeout=30,
            allow_redirects=False,
        )
    except requests.RequestException as error:
        raise AccessSyncError(f"GreenHill Auth could not be reached ({type(error).__name__}).") from error
    if response.status_code != 200:
        raise AccessSyncError(f"GreenHill Auth answered HTTP {response.status_code}.")
    try:
        payload = response.json()
    except ValueError as error:
        raise AccessSyncError("GreenHill Auth did not return JSON.") from error
    if (
        not isinstance(payload, dict)
        or payload.get("complete") is not True
        or not isinstance(payload.get("users"), list)
    ):
        # Without a complete list, a missing person cannot be told apart from
        # one Auth failed to send, so nobody's access may be removed.
        raise AccessSyncError("GreenHill Auth returned an incomplete access snapshot.")
    return payload


def _grants_pms(claims):
    return (
        isinstance(claims, dict)
        and has_pms_access(claims)
        and has_permission_claim(claims)
        and has_role_claim(claims)
        and claims.get("email_verified") is True
    )


def _apply(identity, claims):
    remember_assignment_grants(issuer=identity.issuer, subject=identity.subject, claims=claims)
    sync_auth_organisation_assignments(identity.user, claims)
    sync_auth_shop_assignments(identity.user, claims)


def _revoke(identity):
    remember_assignment_grants(issuer=identity.issuer, subject=identity.subject, claims={})
    clear_auth_organisation_assignments(identity.user)


def apply_snapshot(payload):
    """Apply a complete Auth snapshot to every PMS account."""
    result = AccessSyncResult()
    issuer = settings.OIDC_ISSUER
    directory = payload.get("organization_directory")
    if isinstance(directory, dict):
        # Shops and schools must exist in PMS before placements can map to them.
        sync_auth_organisation_directory({"organization_directory": directory})

    by_subject = {
        str(row["sub"]): row
        for row in payload["users"]
        if isinstance(row, dict) and isinstance(row.get("sub"), (str, int))
    }

    linked = set()
    for identity in AuthIdentity.objects.filter(issuer=issuer).select_related("user"):
        linked.add(identity.subject)
        claims = by_subject.get(identity.subject)
        try:
            with transaction.atomic():
                if _grants_pms(claims) and identity.user.is_active:
                    _apply(identity, claims)
                    result.refreshed += 1
                else:
                    _revoke(identity)
                    result.revoked += 1
        except Exception:
            logger.exception("GreenHill access sync failed for PMS user %s", identity.user_id)
            result.failed.append(identity.subject)

    # People given PMS access in Auth who have never signed in: link or create
    # their account now, as sign-in would, so they can be approvers and
    # reviewers before their first visit.
    for subject, claims in by_subject.items():
        if subject in linked or not _grants_pms(claims):
            continue
        try:
            with transaction.atomic():
                identity = resolve_or_provision_identity(issuer=issuer, subject=subject, claims=claims)
                if identity is None:
                    continue
                _apply(identity, claims)
                result.provisioned += 1
        except Exception:
            logger.exception("GreenHill access sync could not provision Auth subject %s", subject)
            result.failed.append(subject)
    return result


def sync_access_from_auth():
    return apply_snapshot(fetch_snapshot())
