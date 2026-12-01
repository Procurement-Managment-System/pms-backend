# Who can raise purchase requests

Every active staff member may raise and track their own purchase requests. This includes Store Managers. Supplier users and accounts linked to a supplier never can.

## Permission classes

- `IsRequester` (core/permissions.py) allows an authenticated, active user whom `IsInternalUser` allows. It does not apply `IsNotStoreManager`.
- `StoreManagerOwnRequisitionOnly` is added on shared requisition routes. A Store Manager reaches only requests they raised. Any other request answers 404, the same as a request that is not visible.
- `StoreManagerRequesterLookupsOnly` limits Store Managers to the `requester`, `schools`, `departments` and `cost-centers` lookups. The `people` directory answers 403.

## Routes that use them

| Route | Methods | Permission |
| --- | --- | --- |
| `/api/requisitions/my/` | GET, POST | `IsRequester` (owner scoped) |
| `/api/requisitions/my/{id}/` | GET, PATCH | `IsRequester` (owner scoped) |
| `/api/requisitions/my/{id}/submit/` | POST | `IsRequester` (owner scoped) |
| `/api/requisitions/my/{id}/attachments/` | GET, POST | `IsRequester` (owner scoped) |
| `/api/requisitions/my/{id}/attachments/{attachment_id}/` | DELETE | `IsRequester` (owner scoped) |
| `/api/requisitions/{id}/tracking/` | GET | `IsRequester`, `StoreManagerOwnRequisitionOnly` |
| `/api/requisitions/{id}/approval-history/` | GET | `IsRequester`, `StoreManagerOwnRequisitionOnly` |
| `/api/requisitions/{id}/attachments/{attachment_id}/file/` | GET | `IsRequester`, `StoreManagerOwnRequisitionOnly` |
| `/api/requisitions/{id}/attachments/{attachment_id}/download/` | GET | `IsRequester`, `StoreManagerOwnRequisitionOnly` |
| `/api/requisition-lookups/{kind}/` | GET | `IsRequester`, `StoreManagerRequesterLookupsOnly` |

Catalogue items, catalogue categories and departments were already readable by Store Managers.

Everything else stays denied to Store Managers. That covers the shared requisition list and detail, review, approve, return and reject, finance, budgets, procurement, reports, audit, users, roles, configuration and the people directory.

## Department and school

A request's department comes from the requester's organisation assignment (`_requester_departments` in requisitions/views.py). The rules are checked in this order:

1. An active primary `DepartmentMembership` whose school matches the department.
2. If there is none: department head, any active membership, or an active cost centre the user owns.

A Store Manager without an assignment sees "Ask your administrator to assign your school and department." Request creation answers 403 with that message, and the requester lookup returns it as its message.
