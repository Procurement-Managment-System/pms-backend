from datetime import timedelta
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from .models import AuthIdentity

from . import authorization
from .authorization import (  # noqa: F401  (re-exported for core.permissions and others)
    APPROVE_ACADEMIC_PERMISSION,
    APPROVE_NON_ACADEMIC_PERMISSION,
    APPROVE_PERMISSION,
    APPROVE_SHOP_PERMISSION,
    AUDIT_PERMISSION,
    BOARD_INVITED_PERMISSION,
    BOARD_PERMISSION,
    BUDGET_HOLDER_PERMISSION,
    CFO_PERMISSION,
    CONTRACT_PERMISSION,
    DEPARTMENT_HEAD_PERMISSION,
    FINANCE_PERMISSION,
    FINANCE_REVIEW_PERMISSION,
    PROCUREMENT_MANAGER_PERMISSION,
    PROCUREMENT_OFFICER_PERMISSION,
    REQUEST_ALL_SCHOOLS_PERMISSION,
    REQUEST_ALL_SHOPS_PERMISSION,
    REQUEST_PERMISSION,
    REVIEW_ACADEMIC_PERMISSION,
    REVIEW_NON_ACADEMIC_PERMISSION,
    REVIEW_PERMISSION,
    REVIEW_SHOP_PERMISSION,
    SHOP_BUDGET_PERMISSION,
    STORE_PERMISSION,
    SUPPLIER_PERMISSION,
    SYSTEM_ADMIN_PERMISSION,
)

# GreenHill Auth derives claim codes from the human-readable names in its
# catalogue. Some deployments strip punctuation while others use underscores.
# PMS role names are sent as system-qualified codes (for example ``pms.approver``).
AUTH_PERMISSION_CODE_ALIASES = authorization.auth_code_aliases()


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
    "pms.deputy_head_teacher": "Deputy Head Teacher",
    # The role's code before it was renamed from Department Head Teacher.
    "pms.department_head_teacher": "Deputy Head Teacher",
    "pms.head_of_department": "Head of Department",
    "pms.operations_manager": "Operations Manager",
    "pms.head_of_school": "Head of School",
    "pms.head_of_admin": "Head of Admin",
    "pms.rector": "Rector",
    "pms.general_manager": "General Manager",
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
# refreshed at sign-in and whenever the shared Auth session is rechecked. The
# defaults come from ``shared_auth/authorization.py``.
AUTH_MANAGED_ROLE_PERMISSIONS = authorization.role_permissions()
AUTH_ROLE_SIGN_IN_PERMISSIONS = authorization.role_sign_in_permissions()
AUTH_MANAGED_ROLE_NAMES = frozenset(AUTH_MANAGED_ROLE_PERMISSIONS) | frozenset({
    # Remove legacy aliases on SSO refresh so a renamed local group cannot
    # outlive the corresponding Auth grant. Reviewer and Approver were roles
    # until the named reviewer and approver roles replaced them.
    "Reviewer",
    "Approver",
    # Deputy Head Teacher was called Department Head Teacher.
    "Department Head Teacher",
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
        required = AUTH_ROLE_SIGN_IN_PERMISSIONS.get(canonical)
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


def _admin_codes():
    return (
        authorization.role_permissions()[authorization.ADMINISTRATOR_ROLE]
        | frozenset(authorization.ADMINISTRATOR_PERMISSIONS)
    )


def pms_permissions(user, *, account_flags=True, any_workspace=False):
    from core.read_cache import remember

    if not (user and getattr(user, "is_authenticated", False) and user.pk and user.is_active):
        return frozenset()
    return remember(
        ("pms-permissions", user.pk, account_flags, any_workspace),
        lambda: _pms_permissions(user, account_flags=account_flags, any_workspace=any_workspace),
    )


def _pms_permissions(user, *, account_flags=True, any_workspace=False):
    """Every PMS permission code ``user`` holds: the one answer to "may they?".

    * Auth's grant snapshot for a linked account (see ``permission_codes_for_user``).
    * The roles PMS assigns itself (``authorization.LOCAL_ROLES``), from local groups.
    * While staff SSO is off, an account never linked to Auth also gets: the
      default permissions of the Auth roles its local groups name, and the
      System Administrator's for the staff/superuser flags (``account_flags=False``
      leaves the flags out: a staff flag alone does not open the administrator
      workspace). A local System Administrator group gives its permissions only
      while the person works in the administrator workspace (``core.workspace``);
      ``any_workspace=True`` counts them anyway. Every staff account, linked or
      not, holds the default role's.

    Code should test a permission with ``has_pms_permission``; never a group
    name or an account flag.
    """
    if not (user and getattr(user, "is_authenticated", False) and user.pk and user.is_active):
        return frozenset()
    codes = set(permission_codes_for_user(user))
    local = not settings.PMS_SSO_ENABLED and not _is_linked(user)
    names = list(user.groups.values_list("name", flat=True))
    admin_names = [name for name in names if authorization.role_for_group_name(name) == authorization.ADMINISTRATOR_ROLE]
    other_names = [name for name in names if name not in admin_names]
    codes |= authorization.permissions_for_group_names(other_names, auth_roles=local)
    if not settings.PMS_SSO_ENABLED and not local:
        restrictive = [name for name in other_names
                       if authorization.role_for_group_name(name) in authorization.RESTRICTIVE_ROLES]
        codes |= authorization.permissions_for_group_names(restrictive)
    if local and admin_names and (any_workspace or _working_as_admin(user)):
        codes |= authorization.permissions_for_group_names(admin_names)
    if local and account_flags and (user.is_staff or user.is_superuser):
        codes |= _admin_codes()
    if not settings.PMS_SSO_ENABLED and not is_supplier_account(user) and not _is_internal_auditor(names):
        # Without SSO every member of staff but an Internal Auditor holds the default role.
        codes |= authorization.role_permissions()[authorization.DEFAULT_ROLE]
    return frozenset(codes)


def _is_internal_auditor(group_names):
    return any(authorization.role_for_group_name(name) == authorization.INTERNAL_AUDITOR for name in group_names)


def _working_as_admin(user):
    from core.workspace import SYSTEM_ADMIN, makes_current_request, requested_workspace

    return requested_workspace() == SYSTEM_ADMIN and makes_current_request(user)


def _is_linked(user):
    return AuthIdentity.objects.filter(user_id=user.pk, issuer=settings.OIDC_ISSUER).exists()


def is_supplier_account(user):
    """Whether ``user`` is a supplier's login: linked to a supplier account or
    holding the supplier permission (``SUPPLIER_PERMISSION``).

    Suppliers are not GreenHill staff: such an account is never treated as staff.
    """
    if not (user and getattr(user, "is_authenticated", False) and user.pk):
        return False
    from suppliers.models import SupplierAccount

    if SupplierAccount.objects.filter(user_id=user.pk).exists():
        return True
    names = user.groups.values_list("name", flat=True)
    return SUPPLIER_PERMISSION in authorization.permissions_for_group_names(names, auth_roles=False)


def has_pms_permission(user, permission, *, account_flags=True, any_workspace=False):
    return permission in pms_permissions(user, account_flags=account_flags, any_workspace=any_workspace)


def has_any_pms_permission(user, *permissions, account_flags=True, any_workspace=False):
    return bool(pms_permissions(user, account_flags=account_flags, any_workspace=any_workspace) & set(permissions))


def users_with_permission(*permissions, account_flags=True):
    """Active users holding any of ``permissions``, by the rules of ``pms_permissions``.

    For finding people to notify or to assign; deciding what the person making
    a request may do is ``has_pms_permission``'s job.
    """
    from django.contrib.auth.models import Group

    sso = settings.PMS_SSO_ENABLED
    eligible = Q(pk__in=[])
    fresh = timezone.now() - ASSIGNMENT_GRANT_MAX_AGE
    unlinked = ~Q(pk__in=AuthIdentity.objects.filter(issuer=settings.OIDC_ISSUER).values("user"))

    def holding(group_names):
        if not group_names:
            return Q(pk__in=[])
        pattern = "^(" + "|".join(re.escape(name) for name in sorted(group_names)) + ")$"
        return Q(pk__in=Group.objects.filter(name__iregex=pattern, user__isnull=False).values("user"))

    # The review and approval grants are also stored as flags on the identity.
    grant_flags = {REVIEW_PERMISSION: "can_review_requests", APPROVE_PERMISSION: "can_approve_requests"}
    for permission in permissions:
        granted = Q(permission_codes__contains=[permission])
        if permission in grant_flags:
            granted |= Q(**{grant_flags[permission]: True})
        eligible |= Q(pk__in=AuthIdentity.objects.filter(
            granted, issuer=settings.OIDC_ISSUER, grants_checked_at__gte=fresh,
        ).values("user"))
        eligible |= holding(authorization.group_names_granting(permission, auth_roles=False))
        if sso:
            continue
        local = holding(authorization.group_names_granting(permission))
        eligible |= holding(authorization.group_names_granting(permission) & frozenset(
            name for role in authorization.RESTRICTIVE_ROLES for name in authorization.role_group_names(role)
        ))
        if account_flags and permission in _admin_codes():
            local |= Q(is_staff=True) | Q(is_superuser=True)
        eligible |= unlinked & local
        if permission in authorization.role_permissions()[authorization.DEFAULT_ROLE]:
            eligible |= Q(supplier_account__isnull=True) & ~holding(
                authorization.group_names_granting(SUPPLIER_PERMISSION, auth_roles=False)
            ) & ~holding(authorization.role_group_names(authorization.INTERNAL_AUDITOR))
    return get_user_model().objects.filter(eligible, is_active=True)


def sync_auth_roles(user, codes, auth_roles):
    """Mirror Auth-managed roles locally for legacy role-scoped PMS services.

    Other PMS-managed groups (for example Department Head or Budget Holder)
    are retained. Supplier identities are never linked to GreenHill staff SSO.
    """
    from django.contrib.auth.models import Group

    # Only the roles Auth gives: General User is not added to everyone who may
    # raise requests. The requester workspace follows the request permission.
    granted_roles = roles_for_permissions(codes, auth_roles)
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


def step_role_approvers(role_name):
    """Active users who act for the role an approval step names.

    A role PMS knows resolves to its duty permission
    (``authorization.ROLE_DUTY_PERMISSIONS``). A custom name no role answers to
    has no permission behind it, so only a local group of that exact name can
    hold it.
    """
    permission = authorization.duty_permission_for_role_name(role_name)
    if permission is not None:
        return users_with_permission(permission)
    return get_user_model().objects.filter(
        is_active=True, groups__name__iexact=str(role_name or "").strip(),
    ).distinct()


def acts_for_role(user, role_name):
    """Whether ``user`` acts for the role ``role_name`` names (see ``step_role_approvers``)."""
    permission = authorization.duty_permission_for_role_name(role_name)
    if permission is not None:
        return has_pms_permission(user, permission)
    return bool(
        user and user.pk and user.is_active
        and user.groups.filter(name__iexact=str(role_name or "").strip()).exists()
    )


def assignable_staff(permission):
    """Active staff who may be assigned review or approval work: everyone who
    holds ``permission`` (see ``pms_permissions``)."""
    return users_with_permission(permission)


def request_class_staff(duty, *classifications):
    """Staff who hold ``duty`` (review or approve) for any of ``classifications``.

    The duty permission says someone reviews or approves at all; the request
    class permission (``authorization.request_class_permission``) says for
    which requests: academic, non-academic or shop. An unknown classification
    gives nobody.
    """
    permissions = [authorization.request_class_permission(duty, value) for value in classifications]
    permissions = [permission for permission in permissions if permission]
    if not permissions:
        return get_user_model().objects.none()
    return assignable_staff(duty).filter(
        pk__in=users_with_permission(*permissions).values("pk"),
    )


def supplier_account_ids():
    """Supplier logins (see ``is_supplier_account``)."""
    return get_user_model().objects.filter(
        Q(supplier_account__isnull=False)
        | Q(pk__in=users_with_permission(SUPPLIER_PERMISSION).values("pk"))
    ).values("pk")


def non_approver_ids():
    """Accounts that cannot open the approval screens: suppliers are external and
    store managers are kept to the stores workspace."""
    return get_user_model().objects.filter(
        Q(pk__in=users_with_permission(STORE_PERMISSION).values("pk"))
        | Q(pk__in=supplier_account_ids())
    ).values("pk")


def _linked_staff(permission, *, school=None, shop=None, staff=None):
    """Staff holding ``permission`` who are linked to ``school`` or ``shop``.

    The link is an active PMS membership, which the Auth placement and
    shop-grant sync keep up to date. Nobody is assigned by hand in PMS.
    """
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
    staff = assignable_staff(permission) if staff is None else staff
    return staff.filter(
        pk__in=memberships.values("user"),
    ).exclude(pk__in=non_approver_ids())


def organisation_approvers(*, school=None, shop=None):
    """Active staff who approve the requests of ``school`` or ``shop``.

    A person approves when they hold the Approver grant (the Auth
    ``Approver`` role) and are linked to that school (Auth placement) or shop
    (Auth shop grant). Every such person may decide; the first decision
    settles the group.
    """
    return _linked_staff(APPROVE_PERMISSION, school=school, shop=shop)


def requisition_approvers(*, school=None, shop=None, classifications=None):
    """Who approves requisitions for ``school`` or ``shop``.

    The approvers linked to it, plus approvers linked to no school or shop at
    all: they approve for every school and shop. (Budget entry still needs a
    link to the school or shop; see ``organisation_approvers``.)

    ``classifications`` keeps only those who approve that kind of request
    (academic, non-academic, shop services); ``None`` keeps every approver.
    """
    from departments.reviewers import destination_scope_q

    staff = (assignable_staff(APPROVE_PERMISSION) if classifications is None
             else request_class_staff(APPROVE_PERMISSION, *classifications))
    linked = _linked_staff(APPROVE_PERMISSION, school=school, shop=shop, staff=staff)
    if school is not None and (not school.is_active or school.activation_pending):
        return linked
    unattached = staff.filter(
        destination_scope_q(),  # no school or shop given: only the unattached
    ).exclude(pk__in=non_approver_ids())
    return get_user_model().objects.filter(Q(pk__in=linked.values("pk")) | Q(pk__in=unattached.values("pk")))


def shop_reviewers(shop):
    """Active staff who review ``shop``'s requests: the review grant for shop
    requests plus an Auth grant for that shop."""
    return _linked_staff(REVIEW_PERMISSION, shop=shop,
                         staff=request_class_staff(REVIEW_PERMISSION, "shop_services"))


def reviewed_shop_ids(user):
    """IDs of the shops ``user`` reviews for (shop review grant + shop link)."""
    from departments.models import DepartmentMembership

    if not user or not user.pk or not user.is_active:
        return []
    if not request_class_staff(REVIEW_PERMISSION, "shop_services").filter(pk=user.pk).exists():
        return []
    if has_pms_permission(user, STORE_PERMISSION) or is_supplier_account(user):
        return []
    return list(DepartmentMembership.objects.filter(
        user=user, is_active=True, shop__isnull=False,
    ).values_list("shop_id", flat=True).distinct())
