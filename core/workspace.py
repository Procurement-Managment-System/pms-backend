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

from django.conf import settings

WORKSPACE_HEADER = "HTTP_X_PMS_WORKSPACE"

# Workspace ids as the frontend names them (src/access/roleProfiles.ts).
INTERNAL_AUDITOR = "internal-auditor"
STORE_MANAGER = "store-manager"
SUPPLIER = "supplier"
SYSTEM_ADMIN = "system-admin"

# Group-name patterns that give each non-restrictive workspace. They mirror
# ``accessProfileForRoles`` in the frontend.
WORKSPACE_GROUP_PATTERNS = {
    "system-admin": r"^(system administrator|system admin|administrator|admin)$",
    "cfo": r"^(cfo|chief financial officer|executive)$",
    "finance": r"^(finance|finance officer)$",
    "procurement-officer": r"^(procurement|procurement officer|procurement manager)$",
    "budget-holder": r"^(approver|budget holder|budget_holder|budget-holder)$",
    "reviewer": r"^(reviewer|department head|department_head|department-head|hod|head of department)$",
    "contract-officer": r"^(contract officer|contracts officer|contract manager)$",
    "general-user": r"^(general user|general-user|requester|staff)$",
    "board-member": r"^(board|board members?|board-member|board_member)$",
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
    """Whether ``user`` holds a role that opens ``workspace`` (never a restrictive one)."""
    pattern = WORKSPACE_GROUP_PATTERNS.get(workspace)
    if pattern is None or not (user and user.is_authenticated and user.is_active):
        return False
    # A staff flag alone does not count: an auditor marked staff stays an auditor.
    # With SSO the administrator grant comes only from the Administrator role.
    if workspace == "system-admin" and settings.PMS_SSO_ENABLED:
        from shared_auth.grants import SYSTEM_ADMIN_PERMISSION, has_pms_permission

        return has_pms_permission(user, SYSTEM_ADMIN_PERMISSION)
    return user.groups.filter(name__iregex=pattern).exists()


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
