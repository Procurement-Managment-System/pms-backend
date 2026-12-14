# Deployment runbook

This runbook is for the people who release and operate the PMS backend. Every statement here comes from the files in this repository. Anything outside it, such as the server's Caddy configuration, the hosting account or the database provider settings, is marked **not verified**.

## 1. How the backend is deployed today

- **Continuous integration** (`.github/workflows/ci.yml`). Every push and pull request to `dev` or `main` installs `requirements.txt`, then runs `manage.py check`, the full test suite against a PostgreSQL 17 service, and a merge-marker scan.
- **Deployment** happens only on a push to `main`, after the tests pass:
  1. rsync uploads the checkout to `/srv/backend/` on the server (secrets `SERVER_HOST`, `SERVER_USER`, `SSH_PRIVATE_KEY`). The exclude list keeps secrets, caches and uploads out.
  2. Over SSH, the workflow runs `bash docker/deploy.sh` from `/srv/backend`. The script checks the archive mount before running Compose and pruning unused images. The server needs Python 3 and `mountpoint` for this check.
- **Production compose** (`docker-compose.prod.yml`) has these services:
  - `backend` builds the `Dockerfile`, reads `/srv/backend/.env`, stores private uploads on the named volume `payment_evidence` at `/app/private_media`, and mounts the host archive disk at `ARCHIVE_STORAGE_HOST_PATH` (default `/mnt/pms-archive`) as `/app/archive_media`. The host archive mount must exist before deploy; it must be a separate durable filesystem to free primary disk capacity. It exposes port 8000 only on the external Docker network `pms_net`, where Caddy reaches it as `pms-backend`. **The Caddy configuration is not in this repository (not verified).**
  - `finance-notifications` runs `process_finance_notifications --watch`.
  - `scheduler` is optional. It starts only with the `scheduler` profile (section 5).
- **Container start** (`docker/start.sh`, the `Dockerfile` CMD):
  1. `collectstatic`
  2. `migrate --noinput`, unless `RUN_MIGRATIONS_ON_START` is `false`, `0`, `no` or `off`
  3. `bootstrap_cfo --from-env`
  4. Gunicorn with three workers on `${PORT:-8000}`
- **Database:** `DATABASE_URL` when set (connections kept for 600 s; server-side cursors disabled for pooled connections), otherwise `DB_*`. The Dockerfile comment and `RENDER_EXTERNAL_HOSTNAME` refer to Render, and the database is described as Neon in the task brief. **Which provider is live is not verified.**
- **Local development** (`docker-compose.yml`): PostgreSQL 17 and `migrate && runserver` with the source bind-mounted.

### Provision the archive disk

On the deployment server, create the mount point and mount the durable archive filesystem there. Configure the mount to persist across reboots. The default mount point is `/mnt/pms-archive`. If the server uses a different mount point, set `ARCHIVE_STORAGE_HOST_PATH` in `/srv/backend/.env`.

Verify the disk with `mountpoint /mnt/pms-archive` (substitute the configured path if needed) before rerunning the deployment. The deploy script uses the source path resolved by Compose and exits before recreating containers if that path is missing or unmounted.

## 2. Environment variables

Names and meaning only. Never paste values into tickets or chat.

### Core

| Variable | Meaning |
| --- | --- |
| `SECRET_KEY` | Django signing key. Required. |
| `DEBUG` | `True` only for local development. Changes cookie defaults (section 8). |
| `ALLOWED_HOSTS` | Comma-separated host names Django answers. The healthcheck uses the first one. |
| `APP_DOMAIN`, `RENDER_EXTERNAL_HOSTNAME` | Extra host names appended to `ALLOWED_HOSTS`. |
| `CORS_ALLOWED_ORIGINS` | Browser origins allowed to call the API with credentials. |
| `CSRF_TRUSTED_ORIGINS` | Origins trusted for CSRF. Defaults to `CORS_ALLOWED_ORIGINS`. |
| `FRONTEND_URL` | Public app address used in supplier invitation links. |
| `PMS_OPEN_ACCESS` | Temporary compatibility switch. Keep `False`. |
| `DEFAULT_DEPARTMENT_BUDGETS_ENABLED` | Preview switch. When `True`, startup fills missing starter allocations and newly created active departments receive one. Set `False` to stop creating preview budgets; existing allocations are preserved. |
| `DEFAULT_DEPARTMENT_BUDGET_AMOUNT` | Starter amount used by the preview, in the PMS currency (currently UGX). Default `1000000.00`. |
| `SYSTEM_VERSION` | Version label shown by the API. |
| `PORT` | Gunicorn port inside the container (default 8000). |

#### Preview department budgets (temporary)

This preview creates a `DEFAULT-*` cost centre and a starter allocation for
each active department when the backend starts. A newly created active
department receives the same starter allocation automatically. Each preview
allocation also gets a descriptive positive `General procurement budget` line
so the budget screens have usable detail immediately. The operation is
idempotent and never overwrites an allocation or line that already exists.

Item-level budget rows are still deliberately created through the normal
Budget Holder process because they require a real catalogue item, school,
dates, unit cost and quantity. Creating fake item rows would restrict request
matching and could block otherwise valid preview requests.

To pause the preview, set `DEFAULT_DEPARTMENT_BUDGETS_ENABLED=False` in the
backend environment and restart the backend. This stops both startup seeding
and automatic creation for new departments; it does not delete or alter the
`DEFAULT-*` records already created. When the preview is retired, review those
records for reservations and payments before removing them with a separately
reviewed cleanup migration or command.

### GreenHill staff sign-in

PMS uses the registered confidential GreenHill OAuth client. The Auth service
checks PMS system access. PMS keeps the linked user's existing record and
enforces its local roles and workflow assignments.

1. Confirm the existing PMS OAuth client allows `openid profile email pms`,
   supports authorization code with PKCE, and has the exact browser-facing
   PMS callback and post-logout return addresses registered. On the same-origin
   `/backend` proxy, the callback is
   `https://<pms-host>/backend/api/auth/callback/`. When the browser uses a
   dedicated API origin, use `https://<api-host>/api/auth/callback/`. Use the
   existing registration for each environment and ask its owner to resolve
   any differences.
2. In the PMS backend environment, set the values below. Copy the exact
   `issuer` value published by Auth discovery, including `/o` if present.
   Verify that discovery publishes the authorization, token, JWKS and userinfo
   endpoints. `OIDC_DISCOVERY_URL` overrides the default discovery address
   under the issuer. `OIDC_LOGOUT_URL` overrides the central
   `/auth/logout-redirect/` endpoint when it is hosted elsewhere.
   Keep the client secret in the backend service environment.
3. Run `python manage.py migrate`. A person with a verified Auth email, PMS
   system access, and a recognized PMS role is linked automatically on first
   sign-in. PMS links an existing unique active account with that exact email;
   when none exists, it creates an active account with an unusable password.
   Inactive, supplier, duplicate-email, or already-linked accounts fail closed
   for administrator resolution. Manual link commands remain available only
   for resolving exceptional mappings.
4. Deploy the Auth UserInfo changes for stable `sub`, `email`, and
   `email_verified` claims first. Then set `PMS_SSO_ENABLED=True` in staging and redeploy the
   PMS backend and frontend. Leave `PMS_OPEN_ACCESS=False`. Staff password access to the PMS
   app ends when the flag is enabled. External suppliers use the supplier
   sign-in form. The existing Django administration account policy is separate.

PMS accepts Auth's system-scoped role and permission claim codes and maps them
to its internal groups and dotted permission codes. Register and assign the
PMS-scoped Auth codes and staff role grants in
[`greenhill-auth-staff-permissions.md`](greenhill-auth-staff-permissions.md)
before enabling staff SSO. PMS refreshes its compatibility role groups from
those grants at sign-in and on session recheck. Linked active staff appear in
reviewer/approver assignment pickers after PMS verifies the relevant grant.
For category review they must also be active members of the selected shared
department. Verified review and approval grants are used for assignment
eligibility for up to 24 hours. Configure reviewer staff under Organisations
→ Shared departments, then assign them under Catalogue → Reviewer categories.
Those PMS assignments scope work; they do not grant Auth roles or actions.

| Variable | Meaning |
| --- | --- |
| `PMS_SSO_ENABLED` | Controls the staff SSO cutover. Defaults to `False`. |
| `OIDC_ISSUER` | Issuer published in GreenHill discovery metadata. |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | Credentials for the registered PMS client. |
| `OIDC_REDIRECT_URI` | Exact callback address reached by the browser. |
| `FRONTEND_URL` | Public PMS frontend address and registered sign-out return address. |

For staging verification, sign in as a linked staff member, check the user's
existing workspace and records, and reload. Verify that an unlinked staff
member and a user without PMS access receive an appropriate refusal. Sign out
and verify central Auth ends the shared session. While PMS is open, revoke its
Auth grant and confirm the next session check after the 60-second validation
interval ends access. Also verify supplier sign-in and an existing public
invitation link. Staff sessions require a fresh sign-in when the provider's
access token expires. If central Auth is temporarily unavailable during
revalidation, PMS asks the user to retry.

### Database

| Variable | Meaning |
| --- | --- |
| `DATABASE_URL` | Full database URL. When empty, the `DB_*` values are used. |
| `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, `DB_SSLMODE` | Separate connection values. |

### Email

| Variable | Meaning |
| --- | --- |
| `EMAIL_BACKEND` | Defaults to SMTP when `EMAIL_HOST_USER` and `EMAIL_HOST_PASSWORD` are set; otherwise console for local development/tests. Purchase order dispatch and supplier invitations are marked failed without a real transport, and supplier code requests fail with 503. |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `EMAIL_TIMEOUT`, `DEFAULT_FROM_EMAIL` | SMTP settings. Set these on Render so suppliers receive verification-code emails. |

### Files and bootstrap

| Variable | Meaning |
| --- | --- |
| `PRIVATE_MEDIA_ROOT` | Folder for private uploads. Back it up, and never serve it publicly. |
| `ARCHIVE_STORAGE_HOST_PATH` | Existing host mount for a separate, durable archive disk. Production Compose binds this at `/app/archive_media`; missing paths fail deployment instead of silently creating a same-disk directory. |
| `CFO_BOOTSTRAP_USERNAME`, `CFO_BOOTSTRAP_EMAIL`, `CFO_BOOTSTRAP_NAME`, `CFO_BOOTSTRAP_PASSWORD` | Create the first CFO account once. An existing account is never changed. |
| `SAGE_ENABLED`, `SAGE_CLIENT_CLASS` | Stores goods received note (GRN) synchronisation to Sage. |

### Startup and scheduling

| Variable | Meaning |
| --- | --- |
| `RUN_MIGRATIONS_ON_START` | Default `true`. Set `false` when migrations run as a release step. |
| `COMPOSE_PROFILES` | Set to `scheduler` to start the scheduler service. |
| `SCHEDULE_CLEARSESSIONS_SECONDS` | Interval for `clearsessions`. Default 86400; 0 turns it off. |
| `SCHEDULE_ACTIVATE_ORGANISATIONS_SECONDS` | Interval for `activate_organisations`. Default 3600; 0 turns it off. |
| `SCHEDULE_RECORD_PENDING_DELIVERIES_SECONDS` | Interval for `record_pending_deliveries`. Default 900; 0 turns it off. |
| `SCHEDULE_SYNC_PENDING_GRNS_SECONDS` | Interval for `sync_pending_grns`. Default 900; 0 turns it off. |
| `SCHEDULE_FINANCE_NOTIFICATIONS_SECONDS` | Interval for `process_finance_notifications`. Default 0 (off), because the `finance-notifications` service already runs it. |

### Cache, throttling and logging

| Variable | Meaning |
| --- | --- |
| `CACHE_BACKEND`, `CACHE_LOCATION` | Django cache used by DRF throttles and the sign-in limit. The default is per-process memory, so limits count per Gunicorn worker. For a shared count use `django.core.cache.backends.db.DatabaseCache` with a table name, and run `manage.py createcachetable` once. |
| `LOGIN_THROTTLE_RATE` | Sign-in attempts per client address and username, for example `10/m` (the default). |
| `LOG_LEVEL` | Application log level. Default `WARNING`. |
| `DJANGO_LOG_LEVEL` | Django framework log level. Default `ERROR`, which keeps 4xx request warnings quiet. |

### Cookies and proxy

Section 8 explains how to choose these values.

| Variable | Meaning |
| --- | --- |
| `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE` | Send cookies over HTTPS only. |
| `SESSION_COOKIE_SAMESITE`, `CSRF_COOKIE_SAMESITE` | `Lax`, `Strict` or `None`. |
| `SECURE_PROXY_SSL_HEADER` | `HEADER,value` that tells Django the original request was HTTPS. An empty value turns it off. |
| `USE_X_FORWARDED_HOST` | Trust the proxy's forwarded host. |
| `SECURE_HSTS_SECONDS` | HSTS max-age. 0 turns it off. |
| `SECURE_SSL_REDIRECT` | Redirect HTTP to HTTPS. `/healthz` is exempt. |

## 3. Before merging anything to `main`: Neon branch rehearsal and restore point

A push to `main` deploys, and by default it migrates on start. Rehearse first. These steps assume the database is Neon, as the task brief says.

1. **Create a restore point.**
   - In the Neon console, note the current time in UTC and the LSN of the production branch.
   - Create a branch named `pre-release-YYYYMMDD-HHMM` from production at that point. Branches are copy-on-write, so this is cheap.
   - Also take a logical backup: `pg_dump --format=custom --no-owner "$DATABASE_URL" > pms-YYYYMMDD.dump`. Keep it outside the server and record where it is.
   - Back up the `payment_evidence` volume (private uploads): `docker run --rm -v pms-backend_payment_evidence:/data -v "$PWD":/backup alpine tar czf /backup/private-media-YYYYMMDD.tgz -C /data .`. The volume name follows the compose project name `pms-backend`; check it with `docker volume ls`.
2. **Rehearse on a Neon branch.**
   - Create a second branch, `rehearsal-YYYYMMDD`, from production.
   - Run the release candidate locally against it with `DATABASE_URL` set to the branch URL and `DEBUG=False`:
     1. `python manage.py migrate --plan` (read the plan)
     2. `python manage.py migrate --noinput`
     3. `python manage.py seed_procurement_config --only-missing`
     4. `python manage.py check --deploy`
     5. the smoke tests in section 6
3. **Decide.** If the rehearsal fails, stop and fix it on `dev`. Delete the rehearsal branch afterwards and keep the restore-point branch until the release is confirmed.

## 4. Migrations and the seed

- **Separate release step (recommended).**
  1. Set `RUN_MIGRATIONS_ON_START=false` in the server `.env`.
  2. Run `docker compose -f docker-compose.prod.yml run --rm backend python manage.py migrate --noinput` before `up -d`.
  3. Today the CI deploy step does not run this command, so add it to the workflow first or run it by hand over SSH.
- **On start (current default):** each new `backend` container migrates before Gunicorn starts.
- **Seed safely:** always use `python manage.py seed_procurement_config --only-missing`. It creates missing configuration rows and never changes a row an administrator has edited. Without the flag, the command resets seeded rows (approval levels, workflow routes, thresholds, templates, financial periods) to their defaults.
- **CFO bootstrap:** `bootstrap_cfo --from-env` runs on every start and does nothing once the account exists.

## 5. Scheduled jobs

**Option A: compose service.** Set `COMPOSE_PROFILES=scheduler` and the `SCHEDULE_*_SECONDS` values, then run `docker compose -f docker-compose.prod.yml up -d`. The `scheduler` service runs `python manage.py run_scheduled_jobs`. A failing job is logged and the others keep running.

**Option B: cron on the host.** Use one or the other, never both.

```cron
# m   h  dom mon dow  command
0     2  *   *   *    cd /srv/backend && docker compose -f docker-compose.prod.yml exec -T backend python manage.py clearsessions
5     *  *   *   *    cd /srv/backend && docker compose -f docker-compose.prod.yml exec -T backend python manage.py activate_organisations
*/15  *  *   *   *    cd /srv/backend && docker compose -f docker-compose.prod.yml exec -T backend python manage.py record_pending_deliveries
*/15  *  *   *   *    cd /srv/backend && docker compose -f docker-compose.prod.yml exec -T backend python manage.py sync_pending_grns
# The finance worker already runs continuously in the finance-notifications service.
# Without that service, use:
# */5 * * * *  cd /srv/backend && docker compose -f docker-compose.prod.yml exec -T backend python manage.py process_finance_notifications
```

To run every enabled job once by hand: `python manage.py run_scheduled_jobs --once`.

## 6. Smoke tests after a release

1. `curl -fsS https://<api-host>/healthz` returns `{"status": "ok"}`.
2. `curl -fsS https://<api-host>/healthz/ready` returns `{"status": "ok"}`. A 503 means the database is not reachable.
3. `docker compose -f docker-compose.prod.yml ps` shows `backend` as `healthy`.
4. In the browser:
   - sign in as a test account and check that the session cookie is set;
   - open the dashboard;
   - list purchase requests;
   - open one attachment download;
   - sign out.
5. Check that `docker compose logs backend --since 10m` shows no errors and no secrets.
6. If SMTP is configured, retry one failed purchase order dispatch on a test order and confirm delivery.

## 7. Rollback

1. **Code only (no new migrations).** On the server:
   1. `cd /srv/backend`
   2. check out or rsync the previous release
   3. `docker compose -f docker-compose.prod.yml up -d --build`

   Alternatively, revert the merge on `main` and let CI deploy it.
2. **With migrations.**
   - Prefer forward fixes.
   - If the data must go back:
     1. stop `backend`, `finance-notifications` and `scheduler`
     2. restore the Neon restore-point branch (make it the primary branch, or restore to the noted time), or restore the `pg_dump` file
     3. restore the `payment_evidence` archive if uploads changed
     4. deploy the previous release with `RUN_MIGRATIONS_ON_START=false`
   - Only use `migrate <app> <previous_migration>` when the migration is known to be reversible.
3. Run section 6 again.

## 8. Cookie and security values by topology

The defaults keep today's behavior:

- **Production:** Secure cookies, `SameSite=None`, `SECURE_PROXY_SSL_HEADER=HTTP_X_FORWARDED_PROTO,https`, no HSTS, no redirect, no forwarded host.
- **Debug:** `Lax` cookies and no proxy header.

**This runbook does not choose a topology.**

| Setting | A: one site address, same-origin proxy, HTTPS | B: two different addresses, HTTPS |
| --- | --- | --- |
| `SESSION_COOKIE_SECURE` / `CSRF_COOKIE_SECURE` | `True` | `True` |
| `SESSION_COOKIE_SAMESITE` / `CSRF_COOKIE_SAMESITE` | `Lax` | `None` |
| `CORS_ALLOWED_ORIGINS` | the site origin (CORS is barely used) | the frontend origin |
| `CSRF_TRUSTED_ORIGINS` | the site origin | the frontend origin |
| `SECURE_PROXY_SSL_HEADER` | `HTTP_X_FORWARDED_PROTO,https` | `HTTP_X_FORWARDED_PROTO,https` |
| `USE_X_FORWARDED_HOST` | `True` only if the proxy rewrites Host | `False` |
| `SECURE_SSL_REDIRECT` | `True` once HTTPS works end to end | `True` once HTTPS works end to end |
| `SECURE_HSTS_SECONDS` | start at `3600`, raise later | start at `3600`, raise later |

> **Warning for A:** the proxy must set `X-Forwarded-Proto`. Without it, Django sees plain HTTP: `SECURE_SSL_REDIRECT` then loops, and HTTPS-only behavior breaks. Turn on `USE_X_FORWARDED_HOST` only when the proxy overwrites the header, never when it passes through the client's own value.

> **Warning for B:** `SameSite=None` cookies are cross-site. Some browsers block third-party cookies, and when they do, sign-in silently fails. CSRF protection then depends entirely on `CSRF_TRUSTED_ORIGINS` and CORS, so keep both to the exact frontend origin.
>
> HSTS is cached by browsers for its whole duration. Raise it only after HTTPS works on every subdomain.

## 9. Audit log retention

Audit rows cannot be edited or deleted through the application:

- `AuditLog.save()` refuses an existing row, and `AuditLog.delete()` always refuses.
- The default queryset refuses `update()`, `delete()` and `bulk_update()`.
- The Django admin is read-only: no add, change or delete.

Deleting a user still sets `actor` to empty and keeps the row, with the name in `actor_name_snapshot`.

Old rows can only be removed by a deliberate database maintenance procedure, carried out by a database administrator outside the application:

1. Take the restore point in section 3.
2. Record the retention decision, who approved it and the cut-off date.
3. Delete with SQL inside one transaction, scoped by `created_at` (for example `DELETE FROM audit_auditlog WHERE created_at < '<cut-off>'`), after checking the row count with a `SELECT`.
4. Record what was removed and when in the change log kept outside the application.

## Branded supplier email

Set `DEFAULT_FROM_EMAIL` to a sender authorised by the SMTP provider. To
show a sender name, use the format `Display Name <address>`, for example
`GreenHill Procurement <procurement@example.org>`.

Set `FRONTEND_URL` to the exact public address that recipients open in a
browser. Use the public HTTPS address for production so supplier and committee
links work outside the server.

Set `EMAIL_BACKEND=core.email_backend.BrandedSMTPEmailBackend` to enable
`EMAIL_REPLY_TO` and `EMAIL_FOOTER_TEXT`. Use a monitored mailbox for replies.
The footer applies to plain-text bodies. Put a literal `\n` between footer
lines in the environment setting. Leave either setting empty to disable it.

On the Droplet, use the provider's SMTP submission endpoint on port `2525`
and match the provider's TLS requirements. Use a controlled test mailbox for
verification. The following command sends a real test email when run against
SMTP, so run it only when ready to verify production delivery:

```bash
python manage.py sendtestemail test-mailbox@example.org
```

In the received message, check the From display name, Reply-To address and
plain-text footer. Verify the public URL separately with a staging workflow
email, since the Django test email does not include procurement links.
