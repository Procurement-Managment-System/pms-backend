# Budget Holder backend progress

- [x] B0 Baseline full test suite
- [x] B1 Read-only audit and standalone audit commit
- [x] B2 Story fixes in BH order, with tests and full-suite verification for each commit
- [x] B3 Scoped routes needed by the frontend
- [x] B4 End-to-end Budget Holder workflow tests
- [x] B5 Final full suite, OpenAPI validation, and report

## Baseline

Created `feature/budget-holder-check` from clean `dev` at `c106f3e` after a fast-forward update from `origin/dev`.

`DATABASE_URL='' DEBUG=False .venv/bin/python manage.py test --noinput` against the configured PostgreSQL server ran 1,481 tests in 512.182 seconds. The baseline failed with 16 failures, all in `deliveries.tests`. The record-delivery endpoint returned HTTP 200 where the tests expected HTTP 201. There were no test errors or skips. The run used the unchanged code at `c106f3e`.

The initial run stopped at B0.

Siama Ismail's merge `c106f3e` changed the record-delivery response to HTTP 200 on creation while the schema and tests still expected HTTP 201. Fix `d4882d0` restores HTTP 201 for creation. Duplicate requests still return HTTP 400.

The targeted `deliveries.tests` run passed all 21 tests in 2.719 seconds. The full suite passed all 1,481 tests in 455.645 seconds using the same PostgreSQL command above. No tests were skipped.

## Audit

Completed B1 in `82ca19b`. See [Budget Holder backend audit](budget-holder-audit.md) for the story matrix, endpoint permissions, schema diagnostics and frontend route gaps.

## Story progress

- [x] BH-001 Budget Dashboard. Scoped department dashboard allocations to active owned centres and item rows to active centres and departments. The full PostgreSQL suite passed 1,482 tests.
- [x] BH-002 Budget Line Validation. Review actions now respect existing item-level validation failures. The full suite passed 1,483 tests.
- [x] BH-003 Request Review. Scoped shared reads and attachments, review queues and Budget Holder decisions to assigned lines. All 1,484 tests passed.
- [x] BH-004 Budget Approval. Matched review action availability to configured approval limits and used the holder-scoped balance for reservations. All 1,485 tests passed.
- [x] BH-005 Return for Correction. Approval history now records the actual returning branch in a parallel route. A holder outside the cost centre cannot return the request. All 1,486 tests passed.
- [x] BH-006 Budget Rejection. Proved that the existing route rejects blank reasons, saves the reason and tells the requester. All 1,487 tests passed.
- [x] BH-007 Segregation of Duties. Blocked repeat approval across stages, including sequential Finance and Budget Holder roles. All 1,489 tests passed.
- [x] BH-008 Exception Approval. Budget Holders can refer requests that exceed their configured approval authority. Preserved independent Finance authorization and documented both exception APIs. All 1,490 tests passed.
- [x] BH-009 Budget Alerts. High usage and reminder frequency now come from administrator settings. Verified changes to the threshold and repeat suppression on a fresh PostgreSQL test database. All 1,491 tests passed.
- [x] BH-010 Budget Reports. Scoped report generation, spending totals and snapshot access to the holder’s active cost centres. All 1,492 tests passed.

## DECISIONS FOR THE USER

- For a department shared between cost-centre owners, the dashboard counts activity that can be attributed to the holder's lines. Unattributed legacy activity stays in department-wide accounting.
- Request scope uses the current submission's recorded holds first. Legacy requests without holds use dated item plans or an unambiguous owner of the applicable allocations. Ambiguous cross-owner requests are withheld until their budget attribution is clear.
- Spending above the holder's configured approval cap can be referred. An exception route still requires independent Finance authorization and a sufficient budget before approval.
- Alert settings are `budget.alert_high_usage_percent` and `budget.alert_repeat_days`. Migration `configuration.0019_seed_budget_alert_settings` preserves the prior defaults of strictly over 50% and a one-day repeat interval. Exhaustion compares against the configured line amount and quantity.
- Existing department report types and exports serve holders. Legacy unscoped snapshots must be regenerated. Saved scoped snapshots are available while all cost centres recorded for that run are still assigned to the holder.
- Purchase order list and detail show only dispatched orders in the holder's request scope. The overview lists all assigned departments and reuses the same accounting as the department dashboard. Existing approval history, report exports, and recipient notifications serve the other frontend screens.

## B3 verification

All 12 focused tests and all 1,495 full-suite tests passed. Added `GET /api/budget-holder/budget-overview/` and `GET /api/budget-holder/purchase-orders/{id}/`. The existing order list and approval-request notices now use budget line scope.

## B4 verification

All seven workflow tests passed using distinct authenticated sessions. The suite covers returning and resubmitting a request through Finance, rejection notices, independent exception routing, self-approval, outside-holder access, configured alert delivery, and report totals. The workflow test also exposed the missing ordinary justification field. Migration `requisitions.0040_requisition_justification` adds it as optional, so existing requests remain valid. The full PostgreSQL suite passed all 1,502 tests with the migration applied.

## B5 verification and frontend handoff

The final PostgreSQL suite passed all 1,502 tests in 294.409 seconds, up from the green baseline of 1,481. No tests were skipped. Django detected no missing migrations for configuration or requisitions. OpenAPI validated with warnings treated as errors for 34 paths used by the Budget Holder workflow. The full schema also validated and still emits diagnostics elsewhere in the API.

| Method and path | Change |
| --- | --- |
| GET `/api/budget-holder/budget-overview/` | New. Totals and department breakdown for the holder’s active centres. Supports `financial_year`. |
| GET `/api/budget-holder/purchase-orders/` and `/api/budget-holder/purchase-orders/{id}/` | Scoped dispatched list and new read-only detail. |
| GET `/api/requisitions/budget/` and `/api/budget-items/` | Budget amounts, activity and line rows use active ownership. |
| GET `/api/requisitions/review/` and `/api/requisitions/review/{id}/` | Scoped review queue and detail. The holder’s detail includes exact decimal strings for estimated amounts and item budget amounts. |
| GET `/api/requisitions/`, `/api/requisitions/{id}/`, `/api/requisitions/{id}/tracking/`, `/api/requisitions/{id}/approval-history/`, and the attachment `/file/` and `/download/` routes | Shared reads enforce holder visibility. Approval history identifies the actor’s actual branch for a return. |
| POST `/api/requisitions/{id}/approve/`, `/api/requisitions/{id}/return/`, and `/api/requisitions/{id}/reject/` | Budget Holder decisions apply stage and line scope. Approvals also enforce independent stages and the configured limit. |
| POST `/api/requisitions/{id}/budget-exception/`; GET `/api/requisitions/budget-exceptions/` | Referral supports the holder’s approval limit and budget insufficiency. Finance queue and referral responses are documented in OpenAPI. |
| POST `/api/requisitions/my/` and `/api/requisitions/`; PATCH `/api/requisitions/my/{id}/` and `/api/requisitions/{id}/` | Ordinary request justification is optional and is returned in review. |
| GET/POST `/api/reports/`, GET `/api/reports/{id}/` and `/api/reports/{id}/export/` | Holder activity, totals, snapshot access and exports are scoped. |
