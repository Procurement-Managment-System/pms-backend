from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone

from .models import AuthIdentity

REVIEW_PERMISSION = "requisition.review"
APPROVE_PERMISSION = "requisition.approve"
ASSIGNMENT_GRANT_MAX_AGE = timedelta(hours=24)


def assignment_permissions(claims):
    permissions = claims.get("permissions")
    if not settings.OIDC_CLIENT_ID or not isinstance(permissions, dict):
        return set()
    codes = permissions.get(settings.OIDC_CLIENT_ID)
    if not isinstance(codes, list):
        return set()
    return {code for code in codes if isinstance(code, str)}


def remember_assignment_grants(*, issuer, subject, claims):
    codes = assignment_permissions(claims)
    AuthIdentity.objects.filter(issuer=issuer, subject=subject).update(
        can_review_requests=REVIEW_PERMISSION in codes,
        can_approve_requests=APPROVE_PERMISSION in codes,
        grants_checked_at=timezone.now(),
    )


def assignable_staff(permission):
    grant_field = {
        REVIEW_PERMISSION: "auth_identity__can_review_requests",
        APPROVE_PERMISSION: "auth_identity__can_approve_requests",
    }[permission]
    return get_user_model().objects.filter(
        is_active=True,
        auth_identity__issuer=settings.OIDC_ISSUER,
        auth_identity__grants_checked_at__gte=timezone.now() - ASSIGNMENT_GRANT_MAX_AGE,
        **{grant_field: True},
    )
