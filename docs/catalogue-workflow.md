# Versioned catalogue request workflow

New clients explicitly send `routing_mode: catalogue`. Existing rows and clients
default to legacy. Migrations preserve historical request IDs and statuses.

## Review and approval

A request targets one authorised school or shop, optionally a school section,
without a requester department. Each submitted line snapshots classification,
reviewer category, reviewing department, estimating price, approval group and task.
Use-dependent intended use is stored separately from specifications. Incomplete
item setup permits a draft but blocks submission with line-specific errors.
Missing staff never block: when no reviewer, approver or higher approver covers
the request yet, the routing preview returns `warnings` and the request is
submitted and waits at that step until someone holds the role.

Groups are divided by destination/classification. Each configured reviewer
category needs review by its department's members. A reviewer attached to no
department may review every category, but only on requests for the schools or
shops they are attached to (all of them if attached to none). Items without a
reviewer category get one general review by any reviewer whose schools/shops
cover the request. Review is mandatory: when no reviewer covers the school or
shop yet, the review waits for one. A group reaches its approver only after all of its
reviews are approved.
Eligible staff inherit categories from their shared department and need fresh,
issuer-matched Auth Reviewer grants across schools and shops. Claiming a category
claims its active tasks across the request. Other reviewers can see the claimant;
only a still-eligible claimant can decide. A revoked claimant can be replaced.

A group reaches its configured school academic/non-academic approver or shop
services approver only after reviews finish. A fresh Auth Approver grant is
required. All decisions exclude the requester; no administrator fallback or
substitute is invented.

Configured routes and CFO/Board bands use the whole-request amount. Higher stages
enforce stage order, eligibility and quorum. Corrections increment the revision,
recheck budgets/limits and reset affected reviews/higher approvals. Approved
groups and existing fulfilment records are retained. Returned groups release
their funds; rejected groups release them permanently. Corrections cannot edit
another group's lines or change classification. Decisions preserve audit actors,
revisions and prior corrected line content.

## One school or shop budget

OrganisationBudget enforces exactly one school/shop and one row per financial
year. Optional item estimating prices are not spending sublimits. The assigned
school budget holder (owner/academic approver) or shop services approver proposes
the budget. Independent Finance approval activates it. Amendments remain pending
while approved funds/prices stay in effect; reductions below commitments fail.

Approved legacy school BudgetSubmissions are mirrored into this annual pool when
their allocations reconcile exactly. Existing approved submissions can be safely
previewed with `python manage.py sync_approved_school_budgets --school "<school name>"`
and mirrored with the same command plus `--apply`; applying requires a school name.
Existing catalogue pools are never overwritten. Legacy allocation records remain
unchanged. Shop budgets continue to use the organisation-budget flow.

A budget is optional. When the school or shop has an approved budget for the
current financial year, submission reserves the request against it and refuses
a request the budget cannot cover. Without one, the request is submitted and
approved without a budget check or reservation (its approval groups have no
budget). Lines need no estimate: a missing estimate counts as zero; an entered
estimate must be positive.

Submission and corrections lock request/budget before changing reservations.
Historic scoped commitments/payments consume the same pool. Historic funded
requests without a school/shop must be reconciled before activation/use. Legacy
reservation checks also respect an approved organisation pool. No historical
amount, allocation or destination is guessed.

## Procurement integration

Approved groups create one linked approved Requisition fulfilment child per group
after required higher approvals. Existing sourcing, order, service-contract,
delivery and payment APIs operate on that child's approved lines. The group owns
the reservation, so no double reservation occurs. Department is optional for these
service contracts only. Value checks reject prices above approved lines.
Attachments are inherited from the parent.

The parent remains SUBMITTED while groups need review, approval or correction.
It becomes COMPLETED when decisions finish and approved groups can proceed, or
REJECTED when all groups are rejected. COMPLETED does not mean delivery complete.
Legacy whole-request approval endpoints refuse catalogue parents.

## Interfaces and rollout

The frontend's docs/requester-catalogue-routing-handoff.md documents endpoints and
payloads. The new APIs cover previews, scoped queues, category claims/decisions,
group decisions/corrections, higher approvals, and organisation-budget proposal,
amendment and Finance approval. Stale decisions return HTTP 409.

Reviewer/approver decision screens and budget-holder/Finance budget-entry screens
still need to consume these APIs for workflow decisions and shop budgets. Configure
real scoped memberships, eligible Auth staff, published item routing, and approved
budgets/prices before enabling use.
Non-catalogue requests remain legacy.

Local Compose migrations were applied after verifying database host db. The eight
existing local requests retained their IDs/statuses and legacy routing. No real
budgets or Auth accounts were created. Render was not changed.

## Validation

- The full local backend run executed 1,755 tests. It found a missing legacy shop
  role in a test fixture, overly broad Store Manager access to the new queue, and
  a concurrent legacy return retaining stale visibility after a lock wait.
- These were fixed without changing the test runner. The affected regression
  tests and catalogue tests passed together (30 tests). Owner-only previews were
  explicitly documented in the exhaustive Store Manager access test.
- A subsequent focused run passed 33 tests (26 catalogue tests plus the affected
  regressions), including real PostgreSQL races
  for claims across classification groups and submissions against one budget.
- Fulfilment tests cover preserved emergency context and a maximum-length title.
- The final catalogue visibility and organisation run passed 97 tests, including
  school-only memberships without a primary flag and campus-wide catalogue access.
- Django system checks and migration-drift checks passed. The complete suite has
  not been rerun after the targeted fixes.
- Frontend validation: 302 Node tests, 29 focused UI tests, build, UI metrics,
  import boundaries and four requester browser tests passed. Browser checks used
  installed Chrome because the sandbox Playwright executable was absent.


## Items not in the catalogue

Every requisition uses this workflow. The "Other request" form creates a
catalogue-routed requisition for the requester's school or shop; a line without
a catalogue item names the item, says whether it is for academic or
non-academic use (shops are always shop services) and may carry an estimate.
Such lines get the general review, then the school/shop approver, like any
other line. Department-routed requisitions created earlier keep their old
route; the approver's older department queue appears only while it has any.

Approvers claim a group before deciding it; only the claimant decides while
they remain an approver for the school or shop. The approver's Approval queue
lists all catalogue requisitions in one table: waiting for them (with the
claim), in review, and those they approved, returned or rejected.
