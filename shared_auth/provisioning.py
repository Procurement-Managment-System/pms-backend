"""Find or provision the local PMS account for a trusted Auth identity."""

from hashlib import sha256

from django.contrib.auth import get_user_model
from django.db import transaction

from .grants import assignment_permissions, roles_for_permissions
from .models import AuthIdentity


@transaction.atomic
def resolve_or_provision_identity(*, issuer, subject, claims):
    """Return the active PMS identity for a verified, PMS-role-bearing user.

    Existing PMS accounts are linked by the verified work email asserted by
    GreenHill Auth. If there is no matching local account, create one with an
    unusable password. Ambiguous, inactive, supplier, or already-linked local
    accounts fail closed and are never silently merged.
    """
    if (
        not issuer
        or not isinstance(subject, str)
        or not subject.strip()
        or not isinstance(claims, dict)
        or claims.get("email_verified") is not True
    ):
        return None

    email_value = claims.get("email")
    if not isinstance(email_value, str):
        return None
    email = email_value.strip().casefold()
    if not email or "@" not in email:
        return None

    identity = AuthIdentity.objects.select_for_update().select_related("user").filter(
        issuer=issuer, subject=subject.strip(),
    ).first()
    if identity is not None:
        if not identity.user.is_active or _is_supplier(identity.user):
            return None
        return identity if _sync_profile(identity.user, claims, email) else None

    codes = assignment_permissions(claims)
    if not roles_for_permissions(codes, claims.get("roles", [])):
        return None

    User = get_user_model()
    matches = list(
        User.objects.select_for_update().filter(email__iexact=email)[:2]
    )
    if len(matches) > 1:
        return None

    if matches:
        user = matches[0]
        if (
            not user.is_active
            or _is_supplier(user)
            or AuthIdentity.objects.filter(user=user).exists()
        ):
            return None
        if not _sync_profile(user, claims, email):
            return None
    else:
        user = User.objects.create_user(
            username=f"sso-{sha256(subject.encode('utf-8')).hexdigest()[:32]}",
            email=email,
            first_name=(claims.get("given_name") or "").strip()[:150],
            last_name=(claims.get("family_name") or "").strip()[:150],
            password=None,
        )
        if not user.first_name and not user.last_name:
            user.first_name = (claims.get("name") or email.partition("@")[0]).strip()[:150]
            user.save(update_fields=["first_name"])

    return AuthIdentity.objects.create(
        user=user,
        issuer=issuer,
        subject=subject.strip(),
    )


def _is_supplier(user):
    from suppliers.models import SupplierAccount

    return (
        user.groups.filter(name__iexact="Supplier").exists()
        or SupplierAccount.objects.filter(user=user).exists()
    )


def _sync_profile(user, claims, email):
    """Keep the linked local profile aligned with Auth's verified identity."""
    User = get_user_model()
    if User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
        return False

    updates = []
    if user.email != email:
        user.email = email
        updates.append("email")
    for field in ("first_name", "last_name"):
        value = (claims.get("given_name" if field == "first_name" else "family_name") or "").strip()[:150]
        if value and getattr(user, field) != value:
            setattr(user, field, value)
            updates.append(field)
    if updates:
        user.save(update_fields=updates)
    return True
