# Finance and Stores progress

Baseline: all 1,367 tests passed on the PostgreSQL retry. Django check found zero issues, makemigrations found no changes, and compileall passed.

| Task | Status | Commits | Notes |
| --- | --- | --- | --- |
| B1 | TODO | | Manual escalation |
| B2 | TODO | | Finance report overview |
| B3 | TODO | | Finance purchase order search |
| B4 | TODO | | Goods Return Notes |
| B5 | TODO | | Store Manager requester capability |

## Phase 0 inspection

Checked backend dev at `c719159` and frontend dev at `c476bba`. Searched Django URL registrations, the generated OpenAPI schema, recent Git history, and the frontend backend-request notes and callers.

| Item | Backend route and contract | Backend tests | Frontend client | Screen | Notes |
| --- | --- | --- | --- | --- | --- |
| Manual escalation | Missing. Finance GET review and detail plus POST return/reject use `CanAccessFinance`. | Existing review and workflow tests | Existing Finance review/decision clients | Review gives approve, return and reject | Scheduled escalation rules and notifications are separate. |
| Finance overview | Missing. GET admin dashboard summary requires `IsSystemAdmin`. Finance budget dashboard provides budget totals. | Existing dashboard and report tests | Admin overview and report clients | Finance and CFO reports hide admin overview cards | Reuse report and budget domain logic. |
| Finance purchase order search | Missing. GET `/api/finance/purchase-orders/{id}/payment-readiness/` uses `CanAccessFinance` and `PurchaseOrderPaymentReadinessSerializer`. | Existing invoice and readiness tests | Readiness by ID | Invoice entry uses an ID | Existing Procurement and Stores list routes serve separate roles. |
| Goods Return Notes | Missing. Existing Stores receipts, discrepancies and stock movements have separate contracts. | Existing receipt, stock and supplier RBAC tests | Stores receipt and stock clients | Goods Return Notes shows unavailable | Need Stores and supplier-facing contracts. |
| Store Manager requests | Shared requester views use `IsAuthenticated`, `IsInternalUser` and `IsNotStoreManager`. Requester lookups use `IsActiveUser`, `IsInternalUser` and `IsNotStoreManager`. | Existing requester tests and resolver-wide denial tests | Existing requester and organisation lookup clients | Store Manager lacks request creation and request pages | Exact Store Manager gets 403 on the requester routes and all current requisition lookup kinds. Catalogue reads and department list GET already permit Store Manager. |

### Store Manager requester routes

- `/api/requisitions/my/` GET and POST, `my/{id}/` GET and PATCH, `my/{id}/submit/` POST, `my/{id}/attachments/` GET and POST, and `my/{id}/attachments/{attachment_id}/` DELETE use the requester-scoped requisition mixin and currently deny Store Manager.
- Shared `/api/requisitions/{id}/tracking/` and `approval-history/` GET also currently deny Store Manager. Attachment file GET is a separate shared route that also denies Store Manager. Approval history additionally checks the requester, eligible reviewer or administrator.
- `/api/requisition-lookups/{kind}/` GET covers requester, schools, departments, cost-centers and people. The people directory is outside the requester change. Catalogue item and category GET already use `IsStoreManagerReadOnly`. Department list GET uses `IsStoreManager`.
- The requester lookup checks an active primary DepartmentMembership and matching active school/department first. Legacy department assignment can fall back to headship, membership or cost-centre ownership. The current cost-centre lookup lists active records and needs scope for Store Manager.

Schema baseline reports 88 warnings (84 unique) and 183 errors (32 unique).
