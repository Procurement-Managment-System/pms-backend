# DH-001 Department Dashboard

The repository already had an admin dashboard, requisition submission/approval
notifications, and audit services. This change adds a separate department endpoint
and reuses those services. No database migrations are needed.

## API

`GET /api/department/dashboard/?department=1&limit=10`

- Department Heads are identified by `Department.head`, not a client-supplied role.
  Their department is selected automatically; selecting another returns 403.
- Administrators (`is_staff` or `is_superuser`) may select any department. An
  administrator without a headed department must supply `department`.
- Session authentication is explicitly enabled on this endpoint, regardless of
  the global disabled authentication and `PMS_OPEN_ACCESS` setting.
- `limit` defaults to 10, accepts 1–100, and bounds each list independently.
  Counts include all requests; the request list includes every status.
- Pending approval means SUBMITTED at the first active approval level, with an
  active department head, excluding requests made by that head. No active level
  means no pending head approvals. Later levels use their configured Django
  Group role for approval recipients and authorization; missing recipients use
  the existing administrator notification fallback.
- Successful reads create a VIEW audit record targeting the department. Recent
  Activity reads AuditLog entries targeting that department or its requisitions,
  including actions by administrators. It includes the current dashboard read.
- Budget entry and estimates belong to the future **Budget Holder** workflow.
  The Department Head dashboard only reads the selected department's budget.
  `dashboard/services.py` is the integration point for that future workflow.
  It currently returns `managed_by: budget_holder`,
  `status: awaiting_budget_holder`, the authorized `department_id`,
  `available: false` and null amounts. Missing data is never presented as zero.
  No budget write API or financial models are introduced in this DH-001 work.
  Once Budget Holder persistence exists, the adapter must query by department;
  budget period, currency and expenditure definitions belong to that workflow.

## Docker and automated tests

Start Docker Desktop (Linux containers), then run from `pms-backend`:

```powershell
docker compose up -d --build
docker compose exec backend python manage.py test dashboard.tests.DepartmentDashboardTests requisitions --noinput
docker compose exec backend python manage.py test --noinput
docker compose exec backend python manage.py spectacular --file schema.yml --validate
```

These commands run tests against the configured PostgreSQL test database. The
database user must be able to create test databases. Tests do not require deleting
Docker volumes. Existing permission tests elsewhere can be skipped because global
authentication is disabled; the DH-001 permission tests always run.

For a local SQLite fallback with the existing virtual environment:

```powershell
$env:DEBUG = 'False'
$env:DATABASE_URL = 'sqlite:///:memory:'
.\.venv\Scripts\python.exe manage.py test --noinput
```

These environment overrides last for the current terminal; remove DATABASE_URL
before running the server against PostgreSQL. The DEBUG override handles an
execution environment that supplies the invalid boolean value `release`.

## Manual checks in Swagger

1. Sign in through `http://localhost:8000/auth/login/` in the same browser. The
   shared authentication service must be configured and running. For a local
   administrator account, the Django `/admin/login/` session also works.
2. Ensure the signed-in PMS user is the `head` of a Department, or is staff/admin.
3. Open `http://localhost:8000/api/docs/`. Under DEPARTMENT DASHBOARD, expand GET
   `/api/department/dashboard/`, choose Try it out, then Execute. Swagger sends the
   browser's session cookie; a bearer token is not used by this endpoint.
4. As a head, omit `department`: expect 200 and your department's requests. Select
   another department: expect 403. As an administrator, select either department:
   expect 200. Without authentication: expect 403. `limit=0`: expect 400.
5. Submit a valid requisition through the existing requisition endpoint as another
   requester in the department. The head receives the existing approval-request
   notification, and the requisition appears in pending approvals. After head
   approval advances it to Finance, it leaves that pending list and Finance role
   members receive the notification. Use a configured Finance Group/member, or an
   administrator, for the next approval.
6. Confirm the dashboard view and existing requisition actions appear in Recent
   Activity. Another department's audit records must not appear.

Swagger is for manual API checks; `manage.py test` runs automated assertions.

## Files

- `dashboard/views.py`: request validation and department access checks.
- `dashboard/serializers.py`: query and response schemas.
- `dashboard/services.py`: aggregates, pending rules, budget summary and audit activity.
- `dashboard/urls.py`: dashboard route declarations.
- `core/urls.py`: new route, preserving existing routes.
- `requisitions/services.py`: first-level head and later-level role recipients,
  shared by notification delivery and decision authorization.
- `dashboard/tests.py`: DH-001 response, permissions, session, scoping,
  validation, notification and stage transition coverage.
- `requisitions/tests.py`: existing tests adjusted so a head no longer signs the
  Finance stage or receives its approval notification.
- `schema.yml`: regenerated OpenAPI schema.

Existing admin/requisition APIs still have temporary open-access rules. This
change secures the new dashboard; reviewing those existing APIs is a separate
deployment prerequisite for enforcing department isolation across the system.
