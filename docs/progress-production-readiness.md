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
| P4 | Operations and configuration | DONE | `473f396`..`6f082e2` | Start flag, env security settings, login throttle, redacted logging, healthchecks, scheduler, runbook. |
| P5 | Budget Holder purchase orders | DONE | `a488a8a`..`1e0d46f` | `GET /api/budget-holder/purchase-orders/` with the department budget scope. |
| P6 | Finance cost-centre budgets | DONE | `9e25c5e`..`da4e351` | Budget financial years and per cost-centre allocated, committed, spent, available. |
| P7 | Audit log immutability | DONE | `fce1bf1`..`322073d` | Model, queryset and admin guards; dated test rows created, not edited. |
| P8 | End-to-end lifecycle test | DONE | `8c88641` | One API-driven test from request to payment, with isolation checks. |
| P9 | Backend handoff document | DONE | `fa085b2` | docs/backend-handoff.md, unverifiable points marked. |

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

## P4 notes

- How it is deployed today (from the repository): GitHub Actions `ci.yml` tests every push and pull request to `dev` and `main`. On a push to `main` it rsyncs the checkout to `/srv/backend/` on a server over SSH and runs `docker compose -f docker-compose.prod.yml up -d --build`. The production compose has `backend` (Dockerfile, `.env`, private uploads on the `payment_evidence` volume, port 8000 on the external `pms_net` network for Caddy) and `finance-notifications` (`process_finance_notifications --watch`). The Dockerfile ran collectstatic, migrate, `bootstrap_cfo --from-env` and Gunicorn. No Render blueprint or Procfile exists; Render is mentioned only in comments and `RENDER_EXTERNAL_HOSTNAME`. The Caddy configuration and the database provider are outside the repository and not verified.
- (a) `docker/start.sh` keeps the same steps; `RUN_MIGRATIONS_ON_START` defaults to true and `false`, `0`, `no` or `off` skips only `migrate`. Gunicorn now runs with `exec` so it receives container stop signals directly.
- (b) `CACHES` comes from `CACHE_BACKEND` and `CACHE_LOCATION`, defaulting to the per-process memory cache Django used before. The sign-in limit (`LOGIN_THROTTLE_RATE`, default `10/m`) applies to `POST /api/auth/login/`, the only routed sign-in endpoint (`shared_auth` login is not routed; `GET /api/auth/session/` creates no session). It keys on `REMOTE_ADDR` plus the normalised username (hashed), answers 429 with a clear message and `Retry-After`, and logs nothing. Behind a proxy, `REMOTE_ADDR` is the proxy, so the limit is effectively per username there; `X-Forwarded-For` is not trusted because clients can forge it.
- (c) Cookie and proxy settings read from the environment with the previous values as defaults; tests run the settings in subprocesses for DEBUG false, DEBUG true and full overrides. CORS settings are unchanged. `SECURE_REDIRECT_EXEMPT` keeps `/healthz` reachable over HTTP if redirects are later enabled.
- (d) Logging: one console handler with a redacting formatter (passwords, tokens, API keys, authorization, cookies, session and CSRF values, URL credentials, also inside tracebacks). `LOG_LEVEL` (default `WARNING`) and `DJANGO_LOG_LEVEL` (default `ERROR`, so 4xx request warnings stay quiet as before). Email transport failures were already swallowed with fixed messages; a test proves an SMTP failure logged with its exception text leaks no password.
- (e) `backend` in both compose files has a healthcheck running `docker/healthcheck.py` (GET `/healthz` with a Host header taken from `APP_DOMAIN` or the first `ALLOWED_HOSTS` entry). Docker is not installed here, so the compose files were checked by YAML parsing and tests, not by `docker compose config`.
- (f) `manage.py run_scheduled_jobs` (standard library only) runs clearsessions, activate_organisations, record_pending_deliveries and sync_pending_grns on `SCHEDULE_*_SECONDS` intervals; the finance worker is off by default there because its own service already runs it. The optional `scheduler` compose service starts only with the `scheduler` profile, so existing deployments do not change. Cron lines are in the runbook.
- (g) `docs/deployment-runbook.md`.

## P5 notes

- Scope reused exactly: `is_budget_holder` (active user in the Budget Holder group) and `budget_holder_departments` (active departments with an active cost centre owned by the user), as used by `GET /api/requisitions/budget/`. There was no Budget Holder permission class, so `IsBudgetHolder` (internal, not a Store Manager, `is_budget_holder`) was added to core/permissions.py. Administrators who are not Budget Holders are denied (assumption: the task names only the Budget Holder permission).
- Only dispatched orders (`dispatched_at` set) of requests in those departments. Filters run in the database: `department` (must be one of the user's departments, else 403; non-numeric 400), `q` (PO number `PO-%06d`, title, supplier name), `receiving_status` (validated), `page` and `page_size` (max 100). Ordered by newest dispatch. A query-count test proves 5 and 50 orders cost the same.
- The SQL code builder used by the Stores intake search moved to `core/query_codes.py` and is shared.
- New route denied to Suppliers and Store Managers by the resolver-wide RBAC tests (no allowlist entry needed).
- Tests touched apps: requisitions, stores and core 714 tests OK.

## P6 notes

- Models: `configuration.FinancialYear` (used by allocations, budget items and submissions; `FinancialPeriod` is a separate configuration calendar), `BudgetAllocation` (cost centre and year), `BudgetLine`, `BudgetItem`, `ItemBudgetReservation` (request item holds, released on rejection or return) and `PaymentItemAllocation` (confirmed payments split across reservations by `allocate_payment`). Requests have no direct cost-centre field; the reservation chain is the only exact link.
- Routes: `GET /api/finance/budget-financial-years/` and `GET /api/finance/cost-centre-budgets/?financial_year={id}`, both `CanAccessFinance`, tag FINANCE. Rules are documented in `docs/budget-accounting.md` and the module docstring.
- All figures come from correlated subqueries in one query; a test proves 5 and 50 cost centres cost the same. `is_current` uses the Kampala date, tested at 23:30 and 00:30 Kampala on 31 December.
- Schema: the first version added one warning (a component name clash with the existing `BudgetFinancialYearSerializer`); renaming to `FinanceBudgetYearSerializer` brought `spectacular --validate` back to 88 warnings and 183 errors.
- Full suite after P6: 1455 tests OK.

## P7 notes

- Inspection: `AuditLog` (audit/models.py) had the default manager and an `actor` foreign key with `SET_NULL`. The admin already refused add and change but allowed delete. Application code only appends rows (`record_audit`, `audited_*`); `audit/mixins.py` is unused. The only row edit found was `dashboard/tests.py`, which updated `created_at` after creating a row; it now uses `audit.testing.create_audit_log_at`, which sets the clock for the insert.
- Guards: `save()` refuses existing rows, `delete()` refuses, the default queryset refuses `update()`, `delete()` and therefore `bulk_update()`; inserts and `bulk_create` still work. The admin has no add, change or delete permission (no bulk delete action). No migration was needed.
- Users: Django's delete collector applies `SET_NULL` through the plain base manager, so deleting a user keeps its audit rows with `actor` empty (tested). There is no user hard-delete endpoint: `DELETE /api/users/{id}/` only deactivates, and still works for a user with audit rows (tested), so no 409 was needed.
- The runbook (section 9) describes the deliberate database maintenance procedure for old rows.
- Tests: audit, dashboard and users 106 tests OK; `makemigrations --check` reports no changes.

## P8 notes

- `core/test_e2e_lifecycle.py` reuses `BudgetHolderApprovalSetup` and `RequisitionTestBase.payload` from requisitions/tests.py: a configured goods route (Department Head, Budget Holder, Finance), a financial year and a cost-centre allocation. Private file storages point at a temporary folder; email uses Django's locmem test transport.
- Driven through the API: requester draft and submit; three approvals (Finance through its separate budget validation, as the existing helper does); supplier OTP registration, Procurement approval and a supplier document upload; RFQ draft and publish (invitation emails); structured quote with an attachment; Procurement quote review and attachment download; bid evaluation, award and finalise; purchase order generation priced from the quote and dispatch (email); supplier acknowledgement and delivery update; Store Manager receipt draft, discrepancy, photo and verification; invoice recorded by one Finance user and verified by another; payment confirmation.
- Assertions: status after each step, notifications (requester after approval, Procurement after the quote, requester on delivery, invoice recorder on verification), audit entries for the request, supplier, solicitation, order, receipt, invoice and payment.
- Not driven through the API: the clock. Supplier responses open only after the RFQ closes, so the steps from the quote review onward run with `timezone.now` shifted eight days forward; moving the stored closing time instead violates the `solicitation_publication_complete` constraint.
- Configured rules followed rather than the brief: publishing needs at least three invited suppliers (two extra active suppliers are invited and do not quote); the order total must equal the selected quote, so `line_prices` carry the quoted price; verifying the final receipt marks the request RECEIVED and records the requester delivery in the same step, so the request ends DELIVERED (asserted, with the Delivery record).
- Isolation: a user from another department does not see the request in their own list, gets 404 on `my/{id}/` and 403 on the purchase order and Finance invoices. The shared requisition detail intentionally shows submitted requests to every internal user (existing visibility rule), so that route was not asserted as hidden. A supplier outside the RFQ sees no invitations and gets 404 on the invitation, the purchase order and the quote attachment download.
