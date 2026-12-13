"""Provision staff from GreenHill's verified, PMS-scoped role claims."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Q

from .models import AuthIdentity

ROLE_GROUPS = {
    "pms.general_user": "General User",
    "pms.system_administrator": "System Administrator",
    "pms.reviewer": "Reviewer",
    "pms.budget_holder": "Budget Holder",
    "pms.finance": "Finance",
    "pms.finance_officer": "Finance",
    "pms.procurement_officer": "Procurement Officer",
    "pms.procurement_manager": "Procurement Officer",
    "pms.chief_financial_officer": "Chief Financial Officer",
    "pms.cfo": "Chief Financial Officer",
    "pms.contract_officer": "Contract Officer",
    "pms.store_manager": "Store Manager",
    "pms.board_member": "Board Member",
    "pms.internal_auditor": "Internal Auditor",
}


def _role_groups(claims):
    roles = claims.get("roles")
    if not isinstance(roles, list):
        return []
    names = {
        ROLE_GROUPS[role]
        for role in roles if isinstance(role, str) and role in ROLE_GROUPS
    }
    groups = list(Group.objects.filter(name__in=names))
    if "Chief Financial Officer" in names and not any(
        group.name == "Chief Financial Officer" for group in groups
    ):
        groups.extend(Group.objects.filter(name="CFO"))
    return groups


def _set_roles(user, groups):
    group_ids = {group.pk for group in groups}
    if set(user.groups.values_list("pk", flat=True)) != group_ids:
        user.groups.set(group_ids)
    is_staff = any(group.name.casefold() == "system administrator" for group in groups)
    if user.is_staff != is_staff:
        user.is_staff = is_staff
        user.save(update_fields=["is_staff"])


@transaction.atomic
def sync_managed_roles(identity, claims):
    """Update only the roles of accounts that Auth provisioned automatically."""
    if not identity.manages_roles:
        return True
    groups = _role_groups(claims)
    user = get_user_model().objects.select_for_update().get(pk=identity.user_id)
    _set_roles(user, groups)
    return bool(groups)


def identity_for_sign_in(subject, claims):
    existing = AuthIdentity.objects.select_related("user").filter(
        issuer=settings.OIDC_ISSUER, subject=subject,
    )
    identity = existing.first()
    if identity is not None:
        return identity if identity.user.is_active else None

    email = claims.get("email")
    if not isinstance(email, str) or claims.get("email_verified") is False:
        return None
    email = email.strip().casefold()
    User = get_user_model()
    if len(email) > User._meta.get_field("username").max_length:
        return None
    try:
        validate_email(email)
    except ValidationError:
        return None

    groups = _role_groups(claims)
    if not groups:
        return None

    try:
        with transaction.atomic():
            if User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email)).exists():
                return None
            user = User.objects.create_user(username=email, email=email, password=None)
            _set_roles(user, groups)
            return AuthIdentity.objects.create(
                user=user, issuer=settings.OIDC_ISSUER, subject=subject, manages_roles=True,
            )
    except IntegrityError:
        # Another callback may have created the same identity while this request waited.
        return existing.filter(user__is_active=True).first()
