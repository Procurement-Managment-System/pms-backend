"""PMS's default roles and permissions: the one place they are written down.

GreenHill Auth stores PMS's roles, permissions and the links between them, and
sends each person's permission codes to PMS when they sign in. This file is
where PMS keeps its *defaults*, in the same shape as Rxtera's
``config/custom.php``:

``GROUPS``
    Sections for the permissions screen.
``PERMISSIONS``
    PMS permission code -> ``name`` (the permission's name in Auth; Auth derives
    the code it sends from it, so a name must not change), ``description``,
    ``group`` and ``allowed``: the roles that get it by default.
``ROLES``
    The roles PMS ships with. Their Auth codes (``pms.head_of_school``...) are fixed in
    Auth's ``access.role_code``.
``DEFAULT_ROLE``
    The role every person who may raise requests also holds in PMS.
``ADMINISTRATOR_ROLE`` / ``ADMINISTRATOR_PERMISSIONS``
    Permissions the administrator role always keeps; the permissions screen
    cannot take them away, so PMS can never lock out its last administrator.

``python manage.py sync_authorization`` pushes these defaults to Auth. It only
adds what is missing; ``--reset`` puts every listed role back to exactly its
default permissions. After that, PMS's System Administrator manages the roles
from Users & Permissions.
"""

REQUEST_PERMISSION = "pms.request.create"
# Raise requests for any school or shop, not only the ones the person is linked to.
REQUEST_ALL_SCHOOLS_PERMISSION = "pms.request.all_schools"
REQUEST_ALL_SHOPS_PERMISSION = "pms.request.all_shops"
REVIEW_PERMISSION = "pms.requisition.review"
APPROVE_PERMISSION = "pms.requisition.approve"
# Which kinds of request a reviewer or approver acts on. The duty permission
# above says they review or approve at all; one of these says which requests.
REVIEW_ACADEMIC_PERMISSION = "pms.requisition.review.academic"
REVIEW_NON_ACADEMIC_PERMISSION = "pms.requisition.review.non_academic"
REVIEW_SHOP_PERMISSION = "pms.requisition.review.shop"
APPROVE_ACADEMIC_PERMISSION = "pms.requisition.approve.academic"
APPROVE_NON_ACADEMIC_PERMISSION = "pms.requisition.approve.non_academic"
APPROVE_SHOP_PERMISSION = "pms.requisition.approve.shop"
SYSTEM_ADMIN_PERMISSION = "pms.system.admin"
FINANCE_PERMISSION = "pms.finance.access"
FINANCE_REVIEW_PERMISSION = "pms.finance.review"
PROCUREMENT_OFFICER_PERMISSION = "pms.procurement.officer"
PROCUREMENT_MANAGER_PERMISSION = "pms.procurement.manage"
CFO_PERMISSION = "pms.cfo.approve"
CONTRACT_PERMISSION = "pms.contract.manage"
STORE_PERMISSION = "pms.store.manage"
AUDIT_PERMISSION = "pms.audit.read"
# Permissions held through roles PMS manages itself (``LOCAL_ROLES``). Auth may
# also grant them to one of its roles.
BUDGET_HOLDER_PERMISSION = "pms.budget.hold"
SHOP_BUDGET_PERMISSION = "pms.shops.budget"
DEPARTMENT_HEAD_PERMISSION = "pms.department.head"
BOARD_PERMISSION = "pms.board.review"
BOARD_INVITED_PERMISSION = "pms.board.invited"
# Suppliers are not GreenHill staff: this permission stays in PMS (never sent to Auth).
SUPPLIER_PERMISSION = "pms.supplier.portal"

GENERAL_USER = "General User"
# Reviewers: hold ``REVIEW_PERMISSION`` for the schools and shops they are linked to.
DEPUTY_HEAD_TEACHER = "Deputy Head Teacher"
HEAD_OF_DEPARTMENT = "Head of Department"
OPERATIONS_MANAGER = "Operations Manager"
# Approvers: hold ``APPROVE_PERMISSION`` for the schools and shops they are linked to.
HEAD_OF_SCHOOL = "Head of School"
HEAD_OF_ADMIN = "Head of Admin"
RECTOR = "Rector"
GENERAL_MANAGER = "General Manager"
REVIEWER_ROLES = (DEPUTY_HEAD_TEACHER, HEAD_OF_DEPARTMENT, OPERATIONS_MANAGER)
APPROVER_ROLES = (HEAD_OF_SCHOOL, HEAD_OF_ADMIN, RECTOR, GENERAL_MANAGER)
CHIEF_FINANCIAL_OFFICER = "Chief Financial Officer"
CONTRACT_OFFICER = "Contract Officer"
FINANCE = "Finance"
PROCUREMENT_OFFICER = "Procurement Officer"
STORE_MANAGER = "Store Manager"
SYSTEM_ADMINISTRATOR = "System Administrator"
INTERNAL_AUDITOR = "Internal Auditor"

GROUPS = {
    "requests": {"name": "Purchase requests"},
    "approvals": {"name": "Reviews and approvals"},
    "finance": {"name": "Finance"},
    "procurement": {"name": "Procurement and contracts"},
    "stores": {"name": "Stores"},
    "oversight": {"name": "Administration and audit"},
}

PERMISSIONS = {
    REQUEST_PERMISSION: {
        "name": "PMS Request Create",
        "description": "Raise and track their own purchase requests.",
        "group": "requests",
        # Every staff role but the Internal Auditor's (suppliers are not staff).
        "allowed": [
            GENERAL_USER, *REVIEWER_ROLES, *APPROVER_ROLES, CHIEF_FINANCIAL_OFFICER, CONTRACT_OFFICER,
            FINANCE, PROCUREMENT_OFFICER, STORE_MANAGER, SYSTEM_ADMINISTRATOR,
        ],
    },
    REQUEST_ALL_SCHOOLS_PERMISSION: {
        "name": "PMS Request All Schools",
        "description": "Raise requests for any school, not only the schools they are linked to.",
        "group": "requests",
        "allowed": [HEAD_OF_ADMIN, RECTOR, FINANCE, CHIEF_FINANCIAL_OFFICER],
    },
    REQUEST_ALL_SHOPS_PERMISSION: {
        "name": "PMS Request All Shops",
        "description": "Raise requests for any shop, not only the shops they are linked to.",
        "group": "requests",
        "allowed": [GENERAL_MANAGER, OPERATIONS_MANAGER],
    },
    REVIEW_PERMISSION: {
        "name": "Requisition Review",
        "description": "Review requests for the schools and shops they are linked to.",
        "group": "approvals",
        "allowed": [*REVIEWER_ROLES],
    },
    APPROVE_PERMISSION: {
        "name": "Requisition Approve",
        "description": "Approve requests for the schools and shops they are linked to.",
        "group": "approvals",
        "allowed": [*APPROVER_ROLES],
    },
    REVIEW_ACADEMIC_PERMISSION: {
        "name": "Requisition Review Academic",
        "description": "Review academic school requests (with Requisition Review).",
        "group": "approvals",
        "allowed": [DEPUTY_HEAD_TEACHER],
    },
    REVIEW_NON_ACADEMIC_PERMISSION: {
        "name": "Requisition Review Non-academic",
        "description": "Review non-academic school requests (with Requisition Review).",
        "group": "approvals",
        "allowed": [DEPUTY_HEAD_TEACHER, HEAD_OF_DEPARTMENT],
    },
    REVIEW_SHOP_PERMISSION: {
        "name": "Requisition Review Shop",
        "description": "Review shop requests (with Requisition Review).",
        "group": "approvals",
        "allowed": [OPERATIONS_MANAGER],
    },
    APPROVE_ACADEMIC_PERMISSION: {
        "name": "Requisition Approve Academic",
        "description": "Approve academic school requests (with Requisition Approve).",
        "group": "approvals",
        "allowed": [HEAD_OF_SCHOOL, RECTOR],
    },
    APPROVE_NON_ACADEMIC_PERMISSION: {
        "name": "Requisition Approve Non-academic",
        "description": "Approve non-academic school requests (with Requisition Approve).",
        "group": "approvals",
        "allowed": [HEAD_OF_SCHOOL, HEAD_OF_ADMIN, RECTOR],
    },
    APPROVE_SHOP_PERMISSION: {
        "name": "Requisition Approve Shop",
        "description": "Approve shop requests (with Requisition Approve).",
        "group": "approvals",
        "allowed": [GENERAL_MANAGER],
    },
    FINANCE_PERMISSION: {
        "name": "PMS Finance Access",
        "description": "Use the finance workspace: budgets, coding, invoices and payments.",
        "group": "finance",
        "allowed": [CHIEF_FINANCIAL_OFFICER, FINANCE, SYSTEM_ADMINISTRATOR],
    },
    FINANCE_REVIEW_PERMISSION: {
        "name": "PMS Finance Review",
        "description": "Do a Finance officer's work: decide Finance approval steps and budget reviews.",
        "group": "finance",
        "allowed": [FINANCE],
    },
    CFO_PERMISSION: {
        "name": "PMS CFO Approve",
        "description": "Give the CFO sign-off on awards, budgets and configuration.",
        "group": "finance",
        "allowed": [CHIEF_FINANCIAL_OFFICER],
    },
    PROCUREMENT_MANAGER_PERMISSION: {
        "name": "PMS Procurement Manage",
        "description": "Run sourcing, evaluations, suppliers and purchase orders.",
        "group": "procurement",
        "allowed": [PROCUREMENT_OFFICER, SYSTEM_ADMINISTRATOR],
    },
    PROCUREMENT_OFFICER_PERMISSION: {
        "name": "PMS Procurement Officer",
        "description": "Do a Procurement Officer's work: be assigned sourcing, clarifications and orders.",
        "group": "procurement",
        "allowed": [PROCUREMENT_OFFICER],
    },
    CONTRACT_PERMISSION: {
        "name": "PMS Contract Manage",
        "description": "Draft and manage supplier contracts.",
        "group": "procurement",
        "allowed": [CONTRACT_OFFICER],
    },
    STORE_PERMISSION: {
        "name": "PMS Store Manage",
        "description": "Receive deliveries and manage store inventory.",
        "group": "stores",
        "allowed": [STORE_MANAGER],
    },
    SYSTEM_ADMIN_PERMISSION: {
        "name": "PMS System Admin",
        "description": "Administer PMS: users, roles, organisations and settings.",
        "group": "oversight",
        "allowed": [SYSTEM_ADMINISTRATOR],
    },
    AUDIT_PERMISSION: {
        "name": "PMS Audit Read",
        "description": "Read-only oversight of every PMS record.",
        "group": "oversight",
        "allowed": [INTERNAL_AUDITOR],
    },
    BUDGET_HOLDER_PERMISSION: {
        "name": "PMS Budget Hold",
        "description": "Hold school budgets: upload budgets and decide budget-holder stages.",
        "group": "finance",
        "allowed": [],
    },
    SHOP_BUDGET_PERMISSION: {
        "name": "PMS Shops Budget",
        "description": "Hold the shops' budget and approve shop requests.",
        "group": "finance",
        "allowed": [],
    },
    DEPARTMENT_HEAD_PERMISSION: {
        "name": "PMS Department Head",
        "description": "See and review the budgets of the departments they head.",
        "group": "approvals",
        "allowed": [],
    },
    BOARD_PERMISSION: {
        "name": "PMS Board Review",
        "description": "Vote on requests that need Board approval.",
        "group": "approvals",
        "allowed": [],
    },
    BOARD_INVITED_PERMISSION: {
        "name": "PMS Board Invited Review",
        "description": "Only the Board approvals they were invited to; nothing else in PMS.",
        "group": "approvals",
        "allowed": [],
    },
}

#: Permissions PMS keeps to itself: not pushed to Auth's catalogue.
LOCAL_PERMISSIONS = {
    SUPPLIER_PERMISSION: {
        "name": "PMS Supplier Portal",
        "description": "A supplier's login: the supplier portal only, never staff screens.",
    },
}

ROLES = {
    GENERAL_USER: {"description": "Any member of staff who raises purchase requests."},
    DEPUTY_HEAD_TEACHER: {"description": "Reviews academic and non-academic requests for their schools."},
    HEAD_OF_DEPARTMENT: {"description": "Reviews non-academic requests for their schools."},
    OPERATIONS_MANAGER: {"description": "Reviews shop requests for their shops."},
    HEAD_OF_SCHOOL: {"description": "Approves academic and non-academic requests for their schools."},
    HEAD_OF_ADMIN: {"description": "Approves non-academic requests for their schools."},
    RECTOR: {"description": "Approves academic and non-academic requests for their schools."},
    GENERAL_MANAGER: {"description": "Approves shop requests for their shops."},
    CHIEF_FINANCIAL_OFFICER: {"description": "Final finance sign-off."},
    CONTRACT_OFFICER: {"description": "Manages supplier contracts."},
    FINANCE: {"description": "Finance officers."},
    PROCUREMENT_OFFICER: {"description": "Runs procurement."},
    STORE_MANAGER: {"description": "Runs a store; limited to the stores workspace."},
    SYSTEM_ADMINISTRATOR: {"description": "Administers PMS."},
    INTERNAL_AUDITOR: {"description": "Read-only oversight."},
}

DEFAULT_ROLE = GENERAL_USER

# Roles PMS assigns itself (they are not pushed to Auth, and the SSO role sync
# keeps them): role name -> the permissions it gives.
BUDGET_HOLDER = "Budget Holder"
SHOP_BUDGET_HOLDER = "Head of Shops"
DEPARTMENT_HEAD = "Department Head"
BOARD_MEMBER = "Board Member"
INVITED_BOARD_MEMBER = "Board member (invited)"
SUPPLIER = "Supplier"

LOCAL_ROLES = {
    BUDGET_HOLDER: {"permissions": [BUDGET_HOLDER_PERMISSION]},
    SHOP_BUDGET_HOLDER: {"permissions": [SHOP_BUDGET_PERMISSION]},
    DEPARTMENT_HEAD: {"permissions": [DEPARTMENT_HEAD_PERMISSION]},
    BOARD_MEMBER: {"permissions": [BOARD_PERMISSION]},
    INVITED_BOARD_MEMBER: {"permissions": [BOARD_INVITED_PERMISSION]},
    SUPPLIER: {"permissions": [SUPPLIER_PERMISSION]},
}

# Other names a local group may carry for a role (older data and deployments).
# A group is matched to a role by its name, ignoring case.
ROLE_ALIASES = {
    GENERAL_USER: ["general-user", "requester", "staff"],
    DEPUTY_HEAD_TEACHER: ["Department Head Teacher", "Deputy H/T"],
    HEAD_OF_DEPARTMENT: ["HOD"],
    OPERATIONS_MANAGER: [],
    HEAD_OF_SCHOOL: [],
    HEAD_OF_ADMIN: ["Head of Administration"],
    RECTOR: [],
    GENERAL_MANAGER: [],
    CHIEF_FINANCIAL_OFFICER: ["CFO"],
    CONTRACT_OFFICER: ["Contracts Officer", "Contract Manager"],
    FINANCE: ["Finance Officer"],
    PROCUREMENT_OFFICER: ["Procurement", "Procurement Manager"],
    STORE_MANAGER: [],
    SYSTEM_ADMINISTRATOR: ["System Admin", "Administrator", "Admin"],
    INTERNAL_AUDITOR: ["Auditor"],
    BUDGET_HOLDER: ["budget_holder", "budget-holder"],
    SHOP_BUDGET_HOLDER: [],
    DEPARTMENT_HEAD: ["department_head", "department-head"],
    BOARD_MEMBER: ["Board", "Board Members", "board-member", "board_member"],
    INVITED_BOARD_MEMBER: [],
    SUPPLIER: [],
}

ADMINISTRATOR_ROLE = SYSTEM_ADMINISTRATOR
#: Roles that limit what a person may do. Linking an account to Auth never lifts
#: one: without SSO their local groups apply to linked accounts too.
RESTRICTIVE_ROLES = (STORE_MANAGER, INTERNAL_AUDITOR)
ADMINISTRATOR_PERMISSIONS = (SYSTEM_ADMIN_PERMISSION, REQUEST_PERMISSION)


def _snake(text):
    """Auth's code for a permission name (``authentication.access.permission_code``)."""
    from django.utils.text import slugify

    return slugify(str(text or "")).replace("-", "_").strip("_")


def role_permissions():
    """Role name -> frozenset of its default PMS permission codes."""
    granted = {role: set() for role in ROLES}
    for code, permission in PERMISSIONS.items():
        for role in permission["allowed"]:
            granted[role].add(code)
    return {role: frozenset(codes) for role, codes in granted.items()}


#: The permission that stands for each role's own duty. An approval step names
#: a role; its approvers hold this permission. The reviewer roles share
#: ``REVIEW_PERMISSION`` and the approver roles ``APPROVE_PERMISSION``.
ROLE_DUTY_PERMISSIONS = {
    GENERAL_USER: REQUEST_PERMISSION,
    **{role: REVIEW_PERMISSION for role in REVIEWER_ROLES},
    **{role: APPROVE_PERMISSION for role in APPROVER_ROLES},
    CHIEF_FINANCIAL_OFFICER: CFO_PERMISSION,
    CONTRACT_OFFICER: CONTRACT_PERMISSION,
    FINANCE: FINANCE_REVIEW_PERMISSION,
    PROCUREMENT_OFFICER: PROCUREMENT_OFFICER_PERMISSION,
    STORE_MANAGER: STORE_PERMISSION,
    SYSTEM_ADMINISTRATOR: SYSTEM_ADMIN_PERMISSION,
    INTERNAL_AUDITOR: AUDIT_PERMISSION,
    BUDGET_HOLDER: BUDGET_HOLDER_PERMISSION,
    SHOP_BUDGET_HOLDER: SHOP_BUDGET_PERMISSION,
    DEPARTMENT_HEAD: DEPARTMENT_HEAD_PERMISSION,
    BOARD_MEMBER: BOARD_PERMISSION,
    INVITED_BOARD_MEMBER: BOARD_INVITED_PERMISSION,
    SUPPLIER: SUPPLIER_PERMISSION,
}


#: Approval-step names that stand for a duty rather than one role. The
#: Reviewer and Approver roles are gone, but approval levels still carry these
#: names: whoever holds the permission acts for them.
STAGE_DUTY_PERMISSIONS = {
    "reviewer": REVIEW_PERMISSION,
    "approver": APPROVE_PERMISSION,
}


def duty_permission_for_role_name(name):
    """The duty permission of the role called ``name`` (any alias), or ``None``."""
    stage = STAGE_DUTY_PERMISSIONS.get(str(name or "").strip().casefold())
    if stage is not None:
        return stage
    return ROLE_DUTY_PERMISSIONS.get(role_for_group_name(name))


#: Permissions given to a role after it had shipped. Auth only links them once
#: ``sync_authorization`` has run, so PMS does not require them to recognise
#: the role at sign-in: people keep signing in, and gain them after the sync.
ADDED_AFTER_RELEASE = frozenset({
    FINANCE_REVIEW_PERMISSION, PROCUREMENT_OFFICER_PERMISSION,
    REVIEW_ACADEMIC_PERMISSION, REVIEW_NON_ACADEMIC_PERMISSION, REVIEW_SHOP_PERMISSION,
    APPROVE_ACADEMIC_PERMISSION, APPROVE_NON_ACADEMIC_PERMISSION, APPROVE_SHOP_PERMISSION,
    REQUEST_ALL_SCHOOLS_PERMISSION, REQUEST_ALL_SHOPS_PERMISSION,
})


#: (duty permission, request classification) -> the permission for that kind of request.
REQUEST_CLASS_PERMISSIONS = {
    (REVIEW_PERMISSION, "academic"): REVIEW_ACADEMIC_PERMISSION,
    (REVIEW_PERMISSION, "non_academic"): REVIEW_NON_ACADEMIC_PERMISSION,
    (REVIEW_PERMISSION, "shop_services"): REVIEW_SHOP_PERMISSION,
    (APPROVE_PERMISSION, "academic"): APPROVE_ACADEMIC_PERMISSION,
    (APPROVE_PERMISSION, "non_academic"): APPROVE_NON_ACADEMIC_PERMISSION,
    (APPROVE_PERMISSION, "shop_services"): APPROVE_SHOP_PERMISSION,
}


def request_class_permission(duty, classification):
    """The permission to review or approve (``duty``) requests of ``classification``.

    ``classification`` is ``academic``, ``non_academic`` or ``shop_services``;
    anything else has no permission, so nobody may act on it.
    """
    return REQUEST_CLASS_PERMISSIONS.get((duty, classification))


def role_sign_in_permissions():
    """Role name -> the permissions Auth must grant for PMS to recognise the role."""
    return {role: codes - ADDED_AFTER_RELEASE for role, codes in role_permissions().items()}


def local_role_permissions():
    """Local role name -> frozenset of the PMS permission codes it gives."""
    return {role: frozenset(data["permissions"]) for role, data in LOCAL_ROLES.items()}


def role_group_names(role):
    """Every group name, casefolded, that stands for ``role``."""
    return frozenset(name.casefold() for name in [role, *ROLE_ALIASES.get(role, [])])


def role_for_group_name(name):
    """The role a local group name stands for, or ``None``."""
    key = str(name or "").strip().casefold()
    return next((role for role in [*ROLES, *LOCAL_ROLES] if key in role_group_names(role)), None)


def permissions_for_group_names(names, *, auth_roles=True):
    """PMS permission codes given by local groups named ``names``.

    ``auth_roles=False`` counts only the roles PMS assigns itself: with SSO,
    Auth alone decides what its roles give.
    """
    defaults = {**(role_permissions() if auth_roles else {}), **local_role_permissions()}
    codes = set()
    for name in names:
        role = role_for_group_name(name)
        if role in defaults:
            codes |= defaults[role]
            if role == ADMINISTRATOR_ROLE:
                codes |= set(ADMINISTRATOR_PERMISSIONS)
    return frozenset(codes)


def group_names_granting(permission, *, auth_roles=True):
    """Casefolded group names whose role gives ``permission``."""
    defaults = {**(role_permissions() if auth_roles else {}), **local_role_permissions()}
    names = set()
    for role, codes in defaults.items():
        if permission in codes or (role == ADMINISTRATOR_ROLE and permission in ADMINISTRATOR_PERMISSIONS):
            names |= role_group_names(role)
    return frozenset(names)


def auth_code_aliases():
    """Auth's permission code (derived from the name) -> PMS permission code."""
    return {_snake(permission["name"]): code for code, permission in PERMISSIONS.items()}


def code_for_auth_name(name):
    """The PMS code of an Auth permission name, or ``None`` for a permission PMS does not define."""
    key = str(name or "").casefold()
    return next((code for code, p in PERMISSIONS.items() if p["name"].casefold() == key), None)


def auth_name(code):
    return PERMISSIONS[code]["name"]


def locked_auth_permission_names(role_name):
    """Auth permission names ``role_name`` always keeps."""
    if str(role_name or "").casefold() != ADMINISTRATOR_ROLE.casefold():
        return frozenset()
    return frozenset(auth_name(code) for code in ADMINISTRATOR_PERMISSIONS)


def catalogue_defaults():
    """The body ``sync_authorization`` sends to Auth's catalogue endpoint."""
    defaults = role_permissions()
    return {
        "permissions": [
            {"name": p["name"], "description": p["description"]} for p in PERMISSIONS.values()
        ],
        "roles": [
            {
                "name": role,
                "description": data.get("description", ""),
                "permissions": sorted(
                    auth_name(code)
                    for code in defaults[role] | (set(ADMINISTRATOR_PERMISSIONS) if role == ADMINISTRATOR_ROLE else set())
                ),
            }
            for role, data in ROLES.items()
        ],
    }


def _check():
    for code, permission in PERMISSIONS.items():
        unknown = set(permission["allowed"]) - set(ROLES)
        if unknown:
            raise ValueError(f"{code} allows roles that are not in ROLES: {sorted(unknown)}")
        if permission["group"] not in GROUPS:
            raise ValueError(f"{code} is in an unknown group: {permission['group']}")
    for role, data in LOCAL_ROLES.items():
        if role in ROLES:
            raise ValueError(f"{role} cannot be both an Auth role and a local role.")
        unknown = set(data["permissions"]) - set(PERMISSIONS) - set(LOCAL_PERMISSIONS)
        if unknown:
            raise ValueError(f"{role} gives permissions that are not in PERMISSIONS: {sorted(unknown)}")
    seen = {}
    for role in [*ROLES, *LOCAL_ROLES]:
        for name in role_group_names(role):
            if name in seen:
                raise ValueError(f"Group name {name!r} stands for both {seen[name]} and {role}.")
            seen[name] = role
    if set(ROLE_DUTY_PERMISSIONS) != set(ROLES) | set(LOCAL_ROLES):
        raise ValueError("Every role needs exactly one entry in ROLE_DUTY_PERMISSIONS.")
    if DEFAULT_ROLE not in ROLES or ADMINISTRATOR_ROLE not in ROLES:
        raise ValueError("DEFAULT_ROLE and ADMINISTRATOR_ROLE must be listed in ROLES.")
    if not set(ADMINISTRATOR_PERMISSIONS) <= set(PERMISSIONS):
        raise ValueError("ADMINISTRATOR_PERMISSIONS must be listed in PERMISSIONS.")


_check()
