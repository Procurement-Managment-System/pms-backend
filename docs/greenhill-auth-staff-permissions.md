# GreenHill Auth staff permissions for PMS

GreenHill Auth is the source of truth for staff access to PMS. PMS keeps linked
local accounts and organisation assignments, but refreshes the staff role
groups from the Auth role and permission claims at sign-in and during session
revalidation. Auth must return the staff `roles` list and the PMS-client-scoped
`permissions` list. Those groups are a compatibility cache for older PMS
endpoints, not an independent way to grant staff access.

## Defaults live in PMS, the roles live in Auth

PMS's default permissions, roles and role grants are written in
`shared_auth/authorization.py` (groups, permissions with the roles `allowed`
them, roles, the default role and the permissions the System Administrator role
always keeps). `python manage.py sync_authorization` pushes them to GreenHill
Auth: it creates what is missing and keeps changes administrators made since.
`--reset` puts every default role back to exactly its default permissions.
Run it on each deploy, after Auth is reachable.

After that, PMS's System Administrator manages the roles under
Users & Permissions → Roles & permissions (API: `roles/permissions/`). Changes
are saved in Auth and reach people at their next session recheck or the
scheduled `sync_greenhill_access`. A role an administrator adds works through
its permission codes; PMS's workspaces still follow the built-in role names.

The tables below are those defaults.

## Permission codes

| Code | PMS capability |
| --- | --- |
| `pms.request.create` | Create and track a staff requisition |
| `pms.request.all_schools` | Raise requests for any school, not only linked schools (Head of Admin, Rector, Finance, CFO) |
| `pms.request.all_shops` | Raise requests for any shop, not only linked shops (General Manager, Operations Manager) |
| `pms.requisition.review` | Be assigned as a catalogue/request reviewer |
| `pms.requisition.approve` | Be assigned as a school or shop approver |
| `pms.finance.access` | Open Finance workspaces and finance endpoints |
| `pms.cfo.approve` | CFO-only approval and award actions |
| `pms.procurement.manage` | Open and manage Procurement workspaces |
| `pms.contract.manage` | Contract officer actions |
| `pms.store.manage` | Store Manager workspace and actions |
| `pms.system.admin` | System Admin configuration and administration |
| `pms.audit.read` | Auditor read-only oversight |

## Role grants

Grant every code in a row to that Auth role. PMS creates or refreshes only
these managed staff groups from the returned codes. School, shop and shared
department memberships, budget-holder assignments and reviewer/approver
scope remain PMS configuration data.

| Auth staff role | PMS permission codes |
| --- | --- |
| General User | `pms.request.create` |
| Deputy Head Teacher, Head of Department, Operations Manager (reviewers) | `pms.request.create`, `pms.requisition.review` |
| Head of School, Head of Admin, Rector, General Manager (approvers) | `pms.request.create`, `pms.requisition.approve` |
| Chief Financial Officer | `pms.request.create`, `pms.finance.access`, `pms.cfo.approve` |
| Finance | `pms.request.create`, `pms.finance.access` |
| Procurement Officer | `pms.request.create`, `pms.procurement.manage` |
| Contract Officer | `pms.request.create`, `pms.contract.manage` |
| Store Manager | `pms.request.create`, `pms.store.manage` |
| System Administrator | `pms.request.create`, `pms.system.admin`, `pms.finance.access`, `pms.procurement.manage` |
| Internal Auditor | `pms.audit.read` |

`pms.request.all_schools` and `pms.request.all_shops` are role defaults pushed by
`python manage.py sync_authorization`. A role is still recognised at sign-in
without them, so they can be granted or removed per role in Auth at any time.

Auth UserInfo also exposes placement name arrays `campuses`, `schools`, and
`departments`; it does not currently send placement IDs or a `sections` claim.
PMS owns the workflow-level department, reviewer-category, campus, and approval
scope assignments because its records use PMS-local IDs. Do not join the two
systems by display name alone.

If Internal Auditor is not yet an Auth role, create the internal role and assign
it to staff through Auth. Do not use the external Board Member or Evaluation
Committee Member roles for staff login. Suppliers, Board members and Evaluation
Committee members continue using PMS's existing password or invitation/token
flows; this bridge does not link or change those accounts.

## Rollout order

1. Register the codes and role grants above in GreenHill Auth for the PMS
   client. Keep all existing Auth roles and permissions while migrating.
2. Apply PMS migrations and deploy the PMS code while staff SSO is still
   disabled.
3. Enable `PMS_SSO_ENABLED` in staging. Sign in with an account whose verified
   Auth email matches an existing PMS account, and with an Auth account that
   has no local PMS account. Confirm both link or provision automatically and
   receive only the role permissions granted by Auth.
4. Verify requester, reviewer, approver,
   Finance, Procurement, Store Manager, administrator and auditor access with
   representative accounts. Also verify the supplier sign-in and public
   invitation/token flows remain available.
5. Only after those checks pass, enable the flag in production. Do not remove
   the old local role data until the cutover is confirmed and the rollback
   window has passed.

The callback refuses staff sign-in when Auth omits either the role list or the
PMS-client permission list. A role is mirrored only when its required
permission codes are present. The requester workspace is available whenever
`pms.request.create` is granted. Missing codes produce no protected PMS
workspace role. Revoked or expired grants
are removed from the compatibility groups on the next Auth session recheck.
PMS fails closed for staff when Auth cannot be verified. This is why Auth
configuration and linked-account checks must precede turning SSO on.
