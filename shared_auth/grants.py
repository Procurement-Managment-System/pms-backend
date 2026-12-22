from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from .models import AuthIdentity

REVIEW_PERMISSION = "requisition.review"
APPROVE_PERMISSION = "requisition.approve"
REQUEST_PERMISSION = "pms.request.create"
SYSTEM_ADMIN_PERMISSION = "pms.system.admin"
FINANCE_PERMISSION = "pms.finance.access"
PROCUREMENT_MANAGER_PERMISSION = "pms.procurement.manage"
CFO_PERMISSION = "pms.cfo.approve"
CONTRACT_PERMISSION = "pms.contract.manage"
STORE_PERMISSION = "pms.store.manage"
AUDIT_PERMISSION = "pms.audit.read"

# GreenHill Auth derives claim codes from the human-readable names in its
# catalogue. Some deployments strip punctuation while others use underscores.
# PMS role names are sent as system-qualified codes (for example ``pms.approver``).
AUTH_PERMISSION_CODE_ALIASES = {
    "pms_request_create": REQUEST_PERMISSION,
    "requisition_review": REVIEW_PERMISSION,
    "requisition_approve": APPROVE_PERMISSION,
    "pms_system_admin": SYSTEM_ADMIN_PERMISSION,
    "pms_finance_access": FINANCE_PERMISSION,
    "pms_procurement_manage": PROCUREMENT_MANAGER_PERMISSION,
    "pms_cfo_approve": CFO_PERMISSION,
    "pms_contract_manage": CONTRACT_PERMISSION,
    "pms_store_manage": STORE_PERMISSION,
    "pms_audit_read": AUDIT_PERMISSION,
}


def _auth_permission_code_alias(code):
    """Map Auth permission names despite punctuation lost from legacy labels."""
    alias = AUTH_PERMISSION_CODE_ALIASES.get(code)
    if alias is not None:
        return alias

    # The Auth catalogue contains legacy CamelCase names (for example
    # ``PMSRequestCreate``), which Auth slugifies to ``pmsrequestcreate``.
    # Match only against the compact forms of the explicit aliases above so
    # unknown permissions never become PMS permissions by guesswork.
    compact_code = "".join(character for character in code.casefold() if character.isalnum())
    for auth_code, pms_code in AUTH_PERMISSION_CODE_ALIASES.items():
        compact_alias = "".join(
            character for character in auth_code.casefold() if character.isalnum()
        )
        if compact_code == compact_alias:
            return pms_code
    return code


AUTH_ROLE_CODE_ALIASES = {
    "pms.general_user": "General User",
    "pms.reviewer": "Reviewer",
    "pms.approver": "Approver",
    "pms.chief_financial_officer": "Chief Financial Officer",
    "pms.contract_officer": "Contract Officer",
    "pms.finance": "Finance",
    "pms.procurement_officer": "Procurement Officer",
    "pms.store_manager": "Store Manager",
    "pms.system_administrator": "System Administrator",
    "pms.internal_auditor": "Internal Auditor",
}

# These groups remain a compatibility cache for existing PMS services and
# queryset filters. GreenHill Auth permissions are the source; the groups are
# refreshed at sign-in and whenever the shared Auth session is rechecked.
AUTH_MANAGED_ROLE_PERMISSIONS = {
    "General User": frozenset({REQUEST_PERMISSION}),
    "Reviewer": frozenset({REQUEST_PERMISSION, REVIEW_PERMISSION}),
    "Approver": frozenset({REQUEST_PERMISSION, APPROVE_PERMISSION}),
    "Chief Financial Officer": frozenset({REQUEST_PERMISSION, FINANCE_PERMISSION, CFO_PERMISSION}),
    "Contract Officer": frozenset({REQUEST_PERMISSION, CONTRACT_PERMISSION}),
    "Finance": frozenset({REQUEST_PERMISSION, FINANCE_PERMISSION}),
    "Procurement Officer": frozenset({REQUEST_PERMISSION, PROCUREMENT_MANAGER_PERMISSION}),
    "Store Manager": frozenset({REQUEST_PERMISSION, STORE_PERMISSION}),
    "System Administrator": frozenset({
        REQUEST_PERMISSION, SYSTEM_ADMIN_PERMISSION, FINANCE_PERMISSION,
        PROCUREMENT_MANAGER_PERMISSION,
    }),
    "Internal Auditor": frozenset({AUDIT_PERMISSION}),
}
AUTH_MANAGED_ROLE_NAMES = frozenset(AUTH_MANAGED_ROLE_PERMISSIONS) | frozenset({
    # Remove legacy aliases on SSO refresh so a renamed local group cannot
    # outlive the corresponding Auth grant.
    "Finance Officer",
    "CFO",
    "Procurement",
    "Procurement Manager",
    "Contracts Officer",
    "Contract Manager",
    "Auditor",
})
ASSIGNMENT_GRANT_MAX_AGE = timedelta(hours=24)


def assignment_permissions(claims):
    permissions = claims.get("permissions")
    if not settings.OIDC_CLIENT_ID or not isinstance(permissions, dict):
        return set()
    # Auth scopes permission claims by system code ("pms"), while the legacy
    # PMS integration used the OAuth client id as the dictionary key.
    codes = permissions.get("pms")
    if not isinstance(codes, list):
        codes = permissions.get(settings.OIDC_CLIENT_ID)
    if not isinstance(codes, list):
        return set()
    return {
        _auth_permission_code_alias(code)
        for code in codes if isinstance(code, str)
    }


def has_permission_claim(claims):
    """Whether Auth returned the permission list for this PMS OAuth client."""
    permissions = claims.get("permissions")
    codes = permissions.get("pms") if isinstance(permissions, dict) else None
    if not isinstance(codes, list) and isinstance(permissions, dict):
        codes = permissions.get(settings.OIDC_CLIENT_ID)
    return bool(
        settings.OIDC_CLIENT_ID
        and isinstance(codes, list)
    )


def has_role_claim(claims):
    """Whether Auth returned the role list PMS uses for workspace selection."""
    return isinstance(claims.get("roles"), list)


def roles_for_permissions(codes, auth_roles):
    """Validate Auth role names against their required PMS permission codes."""
    codes = set(codes)
    if not isinstance(auth_roles, list):
        auth_roles = []
    granted = set()
    for role in auth_roles:
        if not isinstance(role, str):
            continue
        canonical = AUTH_ROLE_CODE_ALIASES.get(role, role)
        required = AUTH_MANAGED_ROLE_PERMISSIONS.get(canonical)
        if required is not None and required.issubset(codes):
            granted.add(canonical)
    return granted


def permission_codes_for_user(user, *, require_fresh=True):
    """Return the current PMS grant snapshot for a linked Auth user."""
    if not user or not getattr(user, "is_authenticated", False) or not user.pk:
        return frozenset()
    identity = getattr(user, "auth_identity", None)
    if identity is None or identity.issuer != settings.OIDC_ISSUER:
        return frozenset()
    if require_fresh and (
        identity.grants_checked_at is None
        or identity.grants_checked_at < timezone.now() - ASSIGNMENT_GRANT_MAX_AGE
    ):
        return frozenset()
    return frozenset(code for code in identity.permission_codes if isinstance(code, str))


def has_pms_permission(user, permission):
    return permission in permission_codes_for_user(user)


def sync_auth_roles(user, codes, auth_roles):
    """Mirror Auth-managed roles locally for legacy role-scoped PMS services.

    Other PMS-managed groups (for example Department Head or Budget Holder)
    are retained. Supplier identities are never linked to GreenHill staff SSO.
    """
    from django.contrib.auth.models import Group

    granted_roles = roles_for_permissions(codes, auth_roles)
    if REQUEST_PERMISSION in set(codes):
        # All staff with request-create access can also use the requester
        # workspace, even when their Auth account has a specialist role.
        granted_roles.add("General User")
    existing = set(user.groups.values_list("name", flat=True))
    retained = existing - AUTH_MANAGED_ROLE_NAMES
    groups = [Group.objects.get_or_create(name=name)[0] for name in retained | granted_roles]
    user.groups.set(groups)

    # `is_staff` is used by legacy admin checks. Make it mirror the explicit
    # Auth administrator grant so it cannot preserve a stale local privilege.
    should_be_staff = SYSTEM_ADMIN_PERMISSION in set(codes)
    updates = []
    if user.is_staff != should_be_staff:
        user.is_staff = should_be_staff
        updates.append("is_staff")
    # A locally configured superuser flag bypasses many endpoint checks. SSO
    # accounts use the Auth System Administrator permission instead.
    if user.is_superuser:
        user.is_superuser = False
        updates.append("is_superuser")
    if updates:
        user.save(update_fields=updates)


def remember_assignment_grants(*, issuer, subject, claims):
    codes = assignment_permissions(claims)
    identity = AuthIdentity.objects.select_related("user").filter(
        issuer=issuer, subject=subject,
    ).first()
    if identity is None:
        return
    AuthIdentity.objects.filter(pk=identity.pk).update(
        permission_codes=sorted(codes),
        can_review_requests=REVIEW_PERMISSION in codes,
        can_approve_requests=APPROVE_PERMISSION in codes,
        grants_checked_at=timezone.now(),
    )
    sync_auth_roles(identity.user, codes, claims.get("roles", []))


def assignable_staff(permission):
    """Active staff who may be assigned review or approval work.

    GreenHill Auth grants decide this for linked accounts. While staff SSO is
    off, accounts that were never linked use their local PMS roles, as the
    checks in ``core.permissions`` do.
    """
    grant_field = {
        REVIEW_PERMISSION: "auth_identity__can_review_requests",
        APPROVE_PERMISSION: "auth_identity__can_approve_requests",
    }[permission]
    eligible = Q(
        auth_identity__issuer=settings.OIDC_ISSUER,
        auth_identity__grants_checked_at__gte=timezone.now() - ASSIGNMENT_GRANT_MAX_AGE,
        **{grant_field: True},
    )
    if not settings.PMS_SSO_ENABLED:
        from django.contrib.auth.models import Group

        roles = [
            role for role, permissions in AUTH_MANAGED_ROLE_PERMISSIONS.items()
            if permission in permissions
        ]
        # A subquery, so holding several roles never repeats a person.
        eligible |= Q(
            auth_identity__isnull=True,
            pk__in=Group.objects.filter(name__in=roles, user__isnull=False).values("user"),
        )
    return get_user_model().objects.filter(eligible, is_active=True)


#: Accounts that cannot open the approval screens: suppliers are external and
#: store managers are kept to the stores workspace.
NON_APPROVER_ROLES = r"^(supplier|store manager)$"


def _linked_staff(permission, *, school=None, shop=None):
    """Staff holding ``permission`` who are linked to ``school`` or ``shop``.

    The link is an active PMS membership, which the Auth placement and
    shop-grant sync keep up to date. Nobody is assigned by hand in PMS.
    """
    from django.contrib.auth.models import Group
    from departments.models import DepartmentMembership

    if (school is None) == (shop is None):
        raise ValueError("Pass exactly one of school or shop.")
    memberships = DepartmentMembership.objects.filter(is_active=True)
    if shop is not None:
        memberships = memberships.filter(shop=shop)
    else:
        if not school.is_active or school.activation_pending:
            return get_user_model().objects.none()
        memberships = memberships.filter(school=school, shop__isnull=True)
    excluded = Group.objects.filter(name__iregex=NON_APPROVER_ROLES, user__isnull=False).values("user")
    return assignable_staff(permission).filter(
        pk__in=memberships.values("user"),
    ).exclude(pk__in=excluded)


def organisation_approvers(*, school=None, shop=None):
    """Active staff who approve the requests of ``school`` or ``shop``.

    A person approves when they hold the Approver grant (the Auth
    ``Approver`` role) and are linked to that school (Auth placement) or shop
    (Auth shop grant). Every such person may decide; the first decision
    settles the group.
    """
    return _linked_staff(APPROVE_PERMISSION, school=school, shop=shop)


def requisition_approvers(*, school=None, shop=None):
    """Who approves requisitions for ``school`` or ``shop``.

    The approvers linked to it, plus approvers linked to no school or shop at
    all: they approve for every school and shop. (Budget entry still needs a
    link to the school or shop; see ``organisation_approvers``.)
    """
    from django.contrib.auth.models import Group
    from departments.reviewers import destination_scope_q

    linked = organisation_approvers(school=school, shop=shop)
    if school is not None and (not school.is_active or school.activation_pending):
        return linked
    excluded = Group.objects.filter(name__iregex=NON_APPROVER_ROLES, user__isnull=False).values("user")
    unattached = assignable_staff(APPROVE_PERMISSION).filter(
        destination_scope_q(),  # no school or shop given: only the unattached
    ).exclude(pk__in=excluded)
    return get_user_model().objects.filter(Q(pk__in=linked.values("pk")) | Q(pk__in=unattached.values("pk")))


def shop_reviewers(shop):
    """Active staff who review ``shop``'s requests: the Auth ``Reviewer`` role
    plus an Auth grant for that shop."""
    return _linked_staff(REVIEW_PERMISSION, shop=shop)


def reviewed_shop_ids(user):
    """IDs of the shops ``user`` reviews for (Reviewer role + shop grant)."""
    from departments.models import DepartmentMembership

    if not user or not user.pk or not user.is_active:
        return []
    if not assignable_staff(REVIEW_PERMISSION).filter(pk=user.pk).exists():
        return []
    if user.groups.filter(name__iregex=NON_APPROVER_ROLES).exists():
        return []
    return list(DepartmentMembership.objects.filter(
        user=user, is_active=True, shop__isnull=False,
    ).values_list("shop_id", flat=True).distinct())
