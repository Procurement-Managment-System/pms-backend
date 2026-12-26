# PMS backend handoff

This document is for the team that will run and extend the PMS backend. The original handoff was prepared on `feature/production-readiness`. The authentication, health, catalogue notification and integration entry points were rechecked on 26 December 2026 against dev `1bdeb58`. Verify detailed historical notes against current routes, serializers and tests before changing a contract. Local verification is not hosted deployment evidence.

## 1. Architecture

- **Stack:** Django 6.1 with Django REST framework, drf-spectacular for OpenAPI, PostgreSQL, Gunicorn and WhiteNoise for static files.
- **Settings and routing:** settings live in `core/settings.py` and are read with `python-decouple`. URLs are in `core/urls.py`.
- **Authentication:** session authentication through `POST /api/auth/login/` and `GET /api/auth/session/` (users/auth_views.py), with shared Green Hill staff SSO via `/api/auth/sso/login/` and `/api/auth/callback/` when enabled. `PMS_OPEN_ACCESS` defaults to false and must remain false with SSO. Default DRF permissions are `IsInternalUser` and `IsNotStoreManager`, so a new view is internal-only unless it says otherwise.
- **View style:** plain `APIView` and `GenericAPIView` classes with explicit `get`/`post`/`patch` methods. Some older views use mixins.
- **Audit:** recorded through `audit.services` (`record_audit`, `audited_update`, `audited_delete`).
- **Notifications:** sent through `notifications.services.notify_user`; role-scoped visibility and `reconcile_catalogue_alerts` support current eligible recipients and deduplicated late-staffing handoffs via the existing periodic worker. This does not establish external email delivery or new reminder policy.
- **Time zone:** Django runs in UTC. Business dates use the Africa/Kampala date: `configuration.services.organisation_today()` and `organisation_date()`.
- **Private files:** stored under `PRIVATE_MEDIA_ROOT` and served only through authorised views that use `core.files.private_file_response` or the older equivalents. Nothing serves `MEDIA_URL`.

| App | Responsibility |
| --- | --- |
| `core` | Settings, URLs, shared permission classes, health checks, file and logging helpers |
| `users` | Users, roles (Django groups), session sign-in with the sign-in limit, CFO bootstrap |
| `departments` | Schools, departments, memberships, cost centres, requisition form lookups |
| `catalogue` | Catalogue items and categories |
| `configuration` | System settings, financial periods and years, budgets (allocations, lines, items, submissions), procurement rules, workflow routes and stages, escalation rules, archiving, scheduler command |
| `approvals` | Approval levels and rules, delegations, runtime routing and cover |
| `requisitions` | Purchase requests, approvals, Finance budget validation and escalation, sourcing (RFQ/RFP), quotes, bid evaluation, awards, purchase orders, payments, item budget ledger, attachment downloads, Budget Holder orders, Finance cost-centre budgets |
| `evaluations` | Evaluation committee (token links), board members, meetings and decisions |
| `suppliers` | Supplier registration (one-time code), review, documents, supplier portal (RFQs, quotes, quotations, awards, purchase orders, delivery updates) |
| `stores` | Purchase order intake, goods receipts, discrepancies and photos, verification, vendor scoring, stock, issues, adjustments, consumption, Sage GRN sync |
| `deliveries` | Requester delivery records |
| `invoices` | Supplier invoices, matching, verification, payment readiness |
| `contracts` | Contracts with `ContractAccess` |
| `reports` | Report types, generation and export |
| `notifications` | Notifications, templates, rules, Finance notification worker |
| `audit` | Append-only audit log and Finance or Procurement scoped audit views |
| `dashboard` | Admin, department, Finance and Procurement dashboards, Finance review queue |
| `shared_auth` | Green Hill SSO login and callback; session and access rely on verified staff grants. |

## 2. Roles and permission classes

Roles are Django groups. Shared classes are in `core/permissions.py`. Evaluation and board classes are in `evaluations/permissions.py`, and `ContractAccess` is in `contracts/views.py`.

| Class | Allows |
| --- | --- |
| `IsInternalUser` | Authenticated users who are not in the Supplier group and have no supplier account link |
| `IsNotStoreManager` | Users not in the Store Manager group |
| `IsRequester` | Active users allowed by `IsInternalUser`, Store Managers included (requester routes) |
| `StoreManagerOwnRequisitionOnly` | Store Managers only on requisitions they raised; others answer 404 |
| `StoreManagerRequesterLookupsOnly` | Store Managers only on the `requester`, `schools`, `departments` and `cost-centers` lookups |
| `CanAccessProcurement` | Procurement roles or staff, never Suppliers or Store Managers |
| `CanAccessFinance` | General Finance permission. Catalogue publication and catalogue configuration decisions additionally enforce current eligible Finance/Finance Officer access rather than relying solely on this broader permission. |
| `IsBudgetHolder` | Active internal Budget Holders (not Store Managers) |
| `IsStoreManager`, `IsStoreManagerReadOnly`, `IsReceivingStoreManager` (stores/views.py) | Store Manager access; the receiving variant requires the group even for staff |
| `IsSupplier`, `IsActiveSupplier` | Supplier group with an active linked account; the active variant requires ACTIVE status |
| `IsSystemAdmin`, `IsStrictSystemAdmin`, `IsAdminOrReadOnly` | Administration and configuration |
| `IsBoardMember`, `IsBoardMemberOrAdmin`, `IsBoardAdmin` | Board routes |
| `IsEvaluationCommitteeMember…`, score and declaration permissions | Committee routes |
| `ContractAccess` | Contract officers, CFO, staff or superusers (typical; **exact rule not re-verified**) |

### Role by module

| Module | Requester (any staff) | Dept Head | Budget Holder | Finance / CFO | Procurement | Store Manager | Board | Supplier |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Own requests (`requisitions/my/`, tracking, history, attachments) | yes | yes | yes | yes | yes | own only | yes | no |
| Shared requests, review, approve, return, reject | — | stage | stage | stage | yes | no | — | no |
| Department budget | — | own dept | assigned depts | — | — | no | — | no |
| Budget Holder purchase orders | — | — | yes | — | — | no | — | no |
| Finance review, invoices, payments, cost-centre budgets | — | — | — | yes | — | no | — | no |
| Sourcing, awards, purchase orders | — | — | — | — | yes | read some POs | — | no |
| Stores receiving and stock | — | — | — | — | some reads | yes | — | no |
| Board decisions | — | — | — | — | — | — | yes | no |
| Supplier portal | — | — | — | — | — | — | — | own records |
| Users, roles, configuration | admins only | | | | | | | |

"Stage" means the user is an approver of the request's current configured stage (`approval_level_for_user`). The resolver-wide tests in `suppliers/test_rbac.py` enforce the Supplier and Store Manager columns for every `/api/` route.

## 3. Main workflows

1. **Purchase request approval:**
   1. The requester saves a draft and submits it (`requisitions/my/`). Submission reserves item budgets (`requisitions/budget_ledger.py`).
   2. The configured `WorkflowRoute` stages decide the order of approval levels (`approvals.routing`, `requisitions.services`).
   3. The Finance stage first records a separate budget validation (`finance-budget-validation/`).
   4. Return sends the request back to the requester. Rejection is final.
   5. Delegations, cover and escalation rules change who may approve. Finance can notify the CFO (`finance/review/{id}/escalate/`).
2. **Sourcing:**
   - Procurement drafts an RFQ or RFP for an approved request and publishes it. Publishing needs a configured minimum of suppliers (three in the tests) and sends invitation emails.
   - Suppliers ask clarifications and submit one structured quote with attachments before closing.
   - Responses are sealed until closing and opening times. The evaluation committee works through token links.
3. **Award:**
   1. A bid evaluation records a recommendation.
   2. The award picks the winning quote.
   3. Finalising notifies suppliers. Single-source purchases are recorded separately.
4. **Purchase order:**
   - Generated from the approved request; prices can follow the selected quote, and the total must match the quote.
   - Dispatch emails the supplier. It is marked FAILED when no real email transport is configured.
   - The supplier acknowledges or disputes the order, and posts delivery updates.
5. **Receiving:**
   1. The Store Manager drafts goods receipts against outstanding lines, records discrepancies with photos, and verifies.
   2. Verifying the final receipt marks the request RECEIVED and records the requester delivery (DELIVERED).
   3. Verified receipts feed stock and the optional Sage GRN sync.
6. **Invoice and payment:**
   1. Finance records a supplier invoice; it is matched against the order and receipts.
   2. A different Finance user verifies, rejects or holds it.
   3. Payment confirmation records evidence and attributes the amount to item reservations (spent).
7. **Returns:** goods return notes are **not implemented**. There is no route, and the frontend shows an availability message.

## 4. Scheduled jobs

| Command | Purpose | Default interval in `run_scheduled_jobs` |
| --- | --- | --- |
| `clearsessions` | Remove expired sessions | 86400 s |
| `activate_organisations` | Activate records whose effective date arrived | 3600 s |
| `record_pending_deliveries` | Record deliveries for fully received orders | 900 s |
| `sync_pending_grns` | Retry Sage GRN sync | 900 s |
| `process_finance_notifications` | Approval cover and escalation alerts | runs as its own `--watch` service; off in the scheduler unless set |
| `process_approval_rules` | Approval rule processing | **not scheduled anywhere (not verified whether it is still needed)** |

Run them with the optional `scheduler` compose profile or with cron lines. See the runbook.

## 5. Settings and environment variables (names only)

- **Core:** `SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS`, `APP_DOMAIN`, `RENDER_EXTERNAL_HOSTNAME`, `CORS_ALLOWED_ORIGINS`, `CSRF_TRUSTED_ORIGINS`, `FRONTEND_URL`, `PMS_OPEN_ACCESS`, `SYSTEM_VERSION`, `PORT`
- **Database:** `DATABASE_URL`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, `DB_SSLMODE`
- **Email:** `EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `EMAIL_TIMEOUT`, `DEFAULT_FROM_EMAIL`
- **Files and bootstrap:** `PRIVATE_MEDIA_ROOT`, `CFO_BOOTSTRAP_USERNAME`, `CFO_BOOTSTRAP_EMAIL`, `CFO_BOOTSTRAP_NAME`, `CFO_BOOTSTRAP_PASSWORD`
- **Integrations:** `SAGE_ENABLED`, `SAGE_CLIENT_CLASS`
- **Security:** `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SESSION_COOKIE_SAMESITE`, `CSRF_COOKIE_SAMESITE`, `SECURE_PROXY_SSL_HEADER`, `USE_X_FORWARDED_HOST`, `SECURE_HSTS_SECONDS`, `SECURE_SSL_REDIRECT`
- **Operations:** `CACHE_BACKEND`, `CACHE_LOCATION`, `LOGIN_THROTTLE_RATE`, `LOG_LEVEL`, `DJANGO_LOG_LEVEL`, `RUN_MIGRATIONS_ON_START`, `COMPOSE_PROFILES`, `SCHEDULE_CLEARSESSIONS_SECONDS`, `SCHEDULE_ACTIVATE_ORGANISATIONS_SECONDS`, `SCHEDULE_RECORD_PENDING_DELIVERIES_SECONDS`, `SCHEDULE_SYNC_PENDING_GRNS_SECONDS`, `SCHEDULE_FINANCE_NOTIFICATIONS_SECONDS`

Meanings are in `docs/deployment-runbook.md`, section 2.

## 6. Tests

- **Full suite:** from `pms-backend`, with the virtual environment active, run `DATABASE_URL='' python manage.py test --noinput`. If `DEBUG` holds a non-boolean value, prefix `DEBUG=False`. It needs PostgreSQL and recreates `test_pms` only.
- **CI:** the same suite runs on every push and pull request to `dev` and `main`.
- **Useful single modules:**
  - `suppliers.test_rbac` (resolver-wide Supplier and Store Manager access)
  - `core.test_e2e_lifecycle` (one request from submission to payment)
  - `requisitions.test_attachment_downloads`
- **Schema check:** `python manage.py spectacular --validate --file /tmp/schema.yml` reported 88 warnings and 183 errors on this branch, the same as before. New code must not raise these numbers.

## 7. Deployment

See `docs/deployment-runbook.md`. It covers:

- the GitHub Actions deploy to the server with `docker-compose.prod.yml`;
- environment variables;
- the Neon branch rehearsal and restore point;
- migrations and the `--only-missing` seed;
- scheduled jobs, smoke tests and rollback;
- cookie settings per topology;
- audit retention.

## 8. Known gaps and risks

- **Proxy configuration:** Caddy is outside this repository, so it was not checked that private files and `/admin/` are not exposed through it **(not verified)**.
- **Throttle counts:** the default cache is per process, so DRF and sign-in throttles count per Gunicorn worker until a shared cache is configured. Behind a proxy the sign-in limit is effectively per username.
- **Email:** SMTP is selected automatically when `EMAIL_HOST_USER` and `EMAIL_HOST_PASSWORD` are set. Set SMTP on Render so suppliers receive verification-code emails; without a real transport, code requests fail with 503 and purchase order dispatch/invitations are marked failed.
- **Visibility:** submitted requests are visible to every internal user through the shared requisition routes. Store Managers are the exception and see only their own.
- **Missing features:** goods return notes, a supplier invoice and payment view, supplier contracts, supplier delivery documents, supplier document replacement, the support ticket service and Procurement supplier-category settings have no backend routes (see the frontend `docs/backend-requests.md`).
- **Legacy code:** `shared_auth` is mostly legacy and partly routed.
- **Old test helper:** `audit/mixins.py` is unused.
- **Unscheduled command:** `process_approval_rules` is not scheduled by anything in the repository.
- **Health check scope:** healthchecks check liveness only. Readiness (`/healthz/ready`) exists but no compose service waits on it.

## 9. API areas and OpenAPI tags

Tags as written in the schema. This list was taken from the generated schema, so a few tags may be missing **(not exhaustively verified)**.

| Area | Tags |
| --- | --- |
| Requests and approvals | REQUISITIONS, BUDGETS, DEPARTMENT DASHBOARD, BUDGET HOLDER |
| Finance | FINANCE |
| Sourcing and awards | RFQ / RFP, RFQ CLARIFICATIONS, AWARDS, SINGLE SOURCE, PROCUREMENT, EVALUATIONS, BOARD |
| Purchase orders and delivery | PURCHASE ORDERS, PURCHASE ORDER DELIVERY, DELIVERIES |
| Supplier portal and supplier management | SUPPLIERS, SUPPLIER DOCUMENTS, SUPPLIER RFQS, SUPPLIER QUOTES, SUPPLIER QUOTATIONS, SUPPLIER AWARDS, SUPPLIER PURCHASE ORDERS, SUPPLIER DELIVERY UPDATES |
| Stores | STORES |
| Configuration | PROCUREMENT CONFIGURATION, PROCUREMENT RULES, WORKFLOW ROUTES, WORKFLOW ROUTE STAGES, APPROVAL LEVELS, APPROVAL RULES, ESCALATION RULES, DELEGATIONS, FINANCIAL PERIODS, SYSTEM SETTINGS, ARCHIVING, CATALOGUE |
| People and access | USERS, ROLES, USERS & PERMISSIONS |
| Notifications and audit | NOTIFICATIONS, NOTIFICATION TEMPLATES, NOTIFICATION RULES, AUDIT LOGS, ADMIN DASHBOARD |

Health checks (`/healthz`, `/healthz/ready`) and sign-in routes are plain Django views, so they are not in the schema.

## Supplier registration invitations

See [Supplier onboarding](supplier-onboarding.md) for the invitation and
verification routes, email configuration, and RFQ handoff after approval.
