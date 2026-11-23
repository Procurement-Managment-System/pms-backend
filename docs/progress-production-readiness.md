# Production readiness progress

Branch: `feature/production-readiness`, created locally from `dev` at `02455ea`. Never pushed.

## Step 0

- Started from a clean `dev` at `02455ea`.
- Step 0b: the purchase order dispatch email fix existed only on the local `feature/prod-hardening`. `git log --reverse --no-merges dev..feature/prod-hardening` listed one commit, `5ced913 fix(orders): require configured email transport for dispatch` (core/email.py, requisitions/orders.py, its test in suppliers/tests.py, and requisitions/sourcing.py switching to the same shared helper with unchanged behavior). Cherry-picked as `d050031`.
- Baseline after the cherry-pick: full suite 1372 tests OK. `spectacular --validate`: 88 warnings (84 unique), 183 errors (32 unique).

## Tasks

| ID | Task | Status | Commits | Notes |
| --- | --- | --- | --- | --- |
| P1 | Authorised attachment downloads | DONE | `b164740`..`3422c54` | Three download routes, shared helper, quote attachment lists with download URLs. |
| P2 | Production hardening | DONE | `e8d9b9c`..`93370e5` | Seed --only-missing, health checks, database intake filter, transfer exclude lists. |
| P3 | Store Manager purchase requests | DONE | `29bfe38`..`16859c0` | IsRequester on the requester routes; Store Managers scoped to their own requests. |
| P4 | Operations and configuration | TODO | | |
| P5 | Budget Holder purchase orders | TODO | | |
| P6 | Finance cost-centre budgets | TODO | | |
| P7 | Audit log immutability | TODO | | |
| P8 | End-to-end lifecycle test | TODO | | |
| P9 | Backend handoff document | TODO | | |

## P1 inspection and notes

- Models and storage: `RequisitionAttachment.file` uses the default `FileSystemStorage`; `SupplierQuoteAttachment.file`, payment evidence, supplier documents and discrepancy photos use `FileSystemStorage(location=PRIVATE_MEDIA_ROOT)`. `MEDIA_ROOT` equals `PRIVATE_MEDIA_ROOT` (default `private_media/`, production `/app/private_media` on a named Docker volume).
- Serving: `MEDIA_URL` is not set and `core/urls.py` has no `static()` or `serve` route. WhiteNoise serves only `STATIC_ROOT`. Raw upload URLs are therefore **not publicly reachable** through Django. Caddy configuration is not in this repository and could not be checked.
- Serializer fields: `RequisitionAttachmentSerializer` already exposed `file` and `download_url` pointing to the authorised `requisitions/{id}/attachments/{attachment_id}/file/` route. `FinanceDocumentVerificationSerializer` exposes the model `file` field (a relative storage name, not reachable) and now also `download_url`. Quote attachments were not listed in any response before.
- Existing route kept: `GET /api/requisitions/{id}/attachments/{attachment_id}/file/` (inline preview for PDF and images). Its behavior, `download_url` value and tests are unchanged so the frontend previews keep working.
- New: `core/files.py` `private_file_response` (attachment disposition with a sanitized, RFC 5987 encoded name, allowlisted content type else `application/octet-stream`, `nosniff`, `private, no-store`, missing file 404). The supplier document download views were left unchanged.
- New routes: `GET /api/requisitions/{id}/attachments/{attachment_id}/download/` (same permission classes and the same `RequisitionAccessMixin` visibility as the detail and file views); `GET /api/suppliers/me/quotations/{quotation_id}/attachments/{attachment_id}/download/` (`IsActiveSupplier`, own quotations, others 404); `GET /api/requisitions/solicitations/{id}/quotes/{quote_id}/attachments/{attachment_id}/download/` (`CanAccessProcurement` plus the same closing and opening gate as the quotes list, audited as VIEW).
- Evaluators: committee members use token links whose payload has no attachments, and bid evaluation routes do not list quote attachments, so no evaluator download was added. The staff route allows exactly the roles of `SolicitationQuotesView`.
- `attachments` (with `download_url`) added to the supplier portal quotation list and detail and to the Procurement quotes list.

## P2 notes

- (a) `seed_procurement_config --only-missing` uses `get_or_create` for every row the command writes and never changes an existing row; the default run still refreshes seed rows as before. No start script, Dockerfile command, compose file or workflow runs `seed_procurement_config` today, so none needed changing (assumption: adding a seed to startup would change existing deployments). The Dockerfile runs `bootstrap_cfo --from-env`, which was already idempotent; a test now proves a second run, even with different values, changes no user, membership or group.
- (b) `GET /healthz` (no database query) and `GET /healthz/ready` (one `SELECT 1`; 503 with `{"status": "unavailable"}` and never exception text) are plain Django views outside `/api/`, so DRF authentication, permissions and throttles do not apply. Both are named in the Supplier and Store Manager allowlists with a reason; the resolver walk only covers `api/` paths.
- (c) `GET /api/stores/purchase-orders/` now filters in one query plus a count: the computed PO status is expressed as field conditions, outstanding quantity is a PostgreSQL subquery over the JSON order lines minus verified receipt lines, and search uses `PO-%06d` and `REQ-%04d` codes built in SQL. A test compares results and outstanding quantities with the previous Python rule over a mixed fixture and five searches. Search now uses database case-insensitive matching instead of Python `casefold()` (identical for the codes and names in use).
- (d) `.dockerignore` now excludes `.env` and `.env.*` except `.env.example`, `.git`, `.github`, virtual environments, caches, `staticfiles/`, coverage and test results, `db.sqlite3`, `media/` and `private_media/`. In `.github/workflows/ci.yml` only the rsync filter changed: line 75 (`--exclude '.git' --exclude '.github' --exclude '.env'`) became lines 75–80 with `--include '.env.example'` first and the same exclusions as above. A dry run under /tmp transferred only `.env.example` and source files. Excluded paths are also protected from `--delete` on the server.

## P3 inventory and notes

Before P3 (all denied to Store Managers with 403):

| Route | View | Permission before | Store Manager before |
| --- | --- | --- | --- |
| `requisitions/my/` GET, POST | MyRequisitionListCreateView | `IsAuthenticated, IsInternalUser, IsNotStoreManager` | 403 |
| `requisitions/my/{id}/` GET, PATCH | MyRequisitionDetailView | same | 403 |
| `requisitions/my/{id}/submit/` POST | MyRequisitionSubmitView | same | 403 |
| `requisitions/my/{id}/attachments/` GET, POST | MyRequisitionAttachmentListCreateView | same | 403 |
| `requisitions/my/{id}/attachments/{aid}/` DELETE | MyRequisitionAttachmentDetailView | same | 403 |
| `requisitions/{id}/attachments/{aid}/file/` and `/download/` GET | RequisitionAttachmentFileView, RequisitionAttachmentDownloadView | same | 403 |
| `requisitions/{id}/tracking/`, `/approval-history/` GET | RequisitionTrackingView, RequisitionApprovalHistoryView | same | 403 |
| `requisition-lookups/{kind}/` GET (requester, schools, departments, cost-centers, people) | RequisitionLookupView | `IsActiveUser, IsInternalUser, IsNotStoreManager` | 403 |
| Catalogue items and categories, `departments/` GET | catalogue and department views | already allowlisted for Store Managers | 200 |

- Department derivation: `_requester_departments` uses an active primary `DepartmentMembership` whose school matches, otherwise department head, active memberships or an owned active cost centre. Cost centres for the form come from the `cost-centers` lookup kind.
- After P3: the `my/` routes use `IsRequester` (owner scoped by `MyRequisitionAccessMixin`). Tracking, approval history, file and download use `IsRequester` plus `StoreManagerOwnRequisitionOnly` (other requests answer 404). The lookup uses `IsRequester` plus `StoreManagerRequesterLookupsOnly` (`people` stays 403). Board Members and other internal roles keep the same result because `IsRequester` allows exactly the users `IsInternalUser` allowed and only drops the Store Manager exclusion.
- Changed existing assertions: `requisitions.tests.RequisitionAttachmentFileTests.test_store_manager_is_forbidden` and the P1 download denial now expect 404 instead of 403 for a Store Manager opening another user's request, as P3 requires. Both remain denials.
- The resolver-wide Store Manager fixture now has a department membership so POST on requester routes reaches validation rather than the missing-assignment rule.
- Full suite after P3: 1411 tests, 2 failures from the two stale assertions above, fixed and rerun green.
