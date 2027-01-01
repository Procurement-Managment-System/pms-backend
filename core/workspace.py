"""The workspace a person is working in for the current request.

Someone can hold a restrictive role (Auditor, Store Manager) alongside others,
such as System Administrator. The frontend lets them switch workspace and sends
the one in use as the ``X-PMS-Workspace`` header. While they work in another
workspace, the restrictive role stops limiting them.

Administrator access follows the same rule: someone with the System Administrator
role has it while they work in that workspace, even without a staff flag.

The header can only choose among workspaces the person already holds: naming a
workspace they do not hold, or sending nothing, keeps every restriction, exactly
as before this header existed. It never grants a role.
"""

from contextvars import ContextVar
import re

WORKSPACE_HEADER = "HTTP_X_PMS_WORKSPACE"

# Workspace ids as the frontend names them (src/access/roleProfiles.ts).
INTERNAL_AUDITOR = "internal-auditor"
STORE_MANAGER = "store-manager"
SUPPLIER = "supplier"
SYSTEM_ADMIN = "system-admin"

# The permissions that give each non-restrictive workspace (any one of them).
# They mirror the workspaces the frontend offers (src/access/roleProfiles.ts).
def _workspace_permissions():
    from shared_auth import authorization as a

    return {
        "system-admin": (a.SYSTEM_ADMIN_PERMISSION,),
        "cfo": (a.CFO_PERMISSION,),
        "finance": (a.FINANCE_REVIEW_PERMISSION,),
        "procurement-officer": (a.PROCUREMENT_OFFICER_PERMISSION,),
        "budget-holder": (a.APPROVE_PERMISSION, a.BUDGET_HOLDER_PERMISSION, a.SHOP_BUDGET_PERMISSION),
        "reviewer": (a.REVIEW_PERMISSION, a.DEPARTMENT_HEAD_PERMISSION),
        "contract-officer": (a.CONTRACT_PERMISSION,),
        "general-user": (a.REQUEST_PERMISSION,),
        "board-member": (a.BOARD_PERMISSION,),
    }


# Workspaces that never lift a restriction. General User is in the list because
# GreenHill Auth adds it to everyone who may raise requests, Store Managers
# included: counting it would free every Store Manager from their limits.
NEVER_LIFTS = frozenset({INTERNAL_AUDITOR, STORE_MANAGER, SUPPLIER, "general-user"})

_requested_workspace: ContextVar[str | None] = ContextVar("pms_workspace", default=None)
_current_request: ContextVar[object | None] = ContextVar("pms_workspace_request", default=None)


def requested_workspace():
    """The workspace id the current request named, unchecked, or ``None``."""
    return _requested_workspace.get()


class ActiveWorkspaceMiddleware:
    """Remember the ``X-PMS-Workspace`` header for the length of one request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        value = (request.META.get(WORKSPACE_HEADER) or "").strip().lower()
        token = _requested_workspace.set(value if re.fullmatch(r"[a-z-]{1,40}", value) else None)
        request_token = _current_request.set(request)
        try:
            return self.get_response(request)
        finally:
            _current_request.reset(request_token)
            _requested_workspace.reset(token)


def makes_current_request(user):
    """Whether ``user`` sent the current request.

    Permission helpers also run for other people, such as possible approvers.
    The workspace header says nothing about them.
    """
    sender = getattr(_current_request.get(), "user", None)
    return bool(user and sender and user.pk is not None and sender.pk == user.pk)


def holds_workspace(user, workspace):
    """Whether ``user`` holds a permission that opens ``workspace`` (never a restrictive one)."""
    from shared_auth.grants import has_any_pms_permission

    permissions = _workspace_permissions().get(workspace)
    if permissions is None or not (user and user.is_authenticated and user.is_active):
        return False
    # A staff flag alone does not count: an auditor marked staff stays an auditor.
    return has_any_pms_permission(user, *permissions, account_flags=False, any_workspace=True)


def working_in(user, workspace):
    """True when ``user`` sent the current request from ``workspace`` and holds it."""
    return (
        requested_workspace() == workspace
        and makes_current_request(user)
        and holds_workspace(user, workspace)
    )


def working_outside(user, restrictive_workspace):
    """True when ``user`` is working in a workspace they hold other than ``restrictive_workspace``.

    The restrictive role then does not apply to this request.
    """
    workspace = requested_workspace()
    if not workspace or workspace in NEVER_LIFTS or workspace == restrictive_workspace:
        return False
    return makes_current_request(user) and holds_workspace(user, workspace)


#: The order workspaces are offered in: the first is where a person lands.
WORKSPACE_ORDER = (
    "system-admin", "budget-holder", "reviewer", "procurement-officer", "contract-officer",
    "cfo", "finance", "board-member", INTERNAL_AUDITOR, "general-user",
)
#: A Board member invited for particular requests sees only those.
INVITED_BOARD = "board-invited"


def assigned_workspaces(user):
    """The workspaces ``user`` may open, worked out from their permissions.

    A supplier, an invited Board member and a Store Manager get only their own
    workspace. Owning a school or reviewing for a school or shop also opens the
    Budget Holder or Reviewer workspace, and being chosen as the officer of an
    open contract opens the Contract Officer workspace.
    """
    from shared_auth import authorization as a
    from shared_auth.grants import has_pms_permission, is_supplier_account, reviewed_shop_ids

    if not (user and user.is_authenticated and user.is_active):
        return []
    if is_supplier_account(user):
        return [SUPPLIER]
    if has_pms_permission(user, a.BOARD_INVITED_PERMISSION):
        return [INVITED_BOARD]
    if has_pms_permission(user, a.STORE_PERMISSION):
        return [STORE_MANAGER]

    def holds(workspace):
        if workspace == INTERNAL_AUDITOR:
            return has_pms_permission(user, a.AUDIT_PERMISSION)
        if holds_workspace(user, workspace):
            return True
        if workspace == "budget-holder":
            return user.owned_campuses.filter(is_active=True, activation_pending=False).exists()
        if workspace == "reviewer":
            from departments.reviewers import reviewer_scopes

            return reviewer_scopes(user).exists() or bool(reviewed_shop_ids(user))
        if workspace == "contract-officer":
            # Chosen as the officer of a contract that is still being worked on.
            return user.assigned_contracts.exclude(status__in=("REJECTED", "TERMINATED", "CLOSED")).exists()
        return False

    return [workspace for workspace in WORKSPACE_ORDER if holds(workspace)]
