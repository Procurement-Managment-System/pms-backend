# Budget accounting

Budget Holders enter or upload budgets. Existing Finance and CFO document
review remains in place. General users cannot read budget endpoints.

## Structure

- `FinancialYear` contains the accounting year.
- `BudgetAllocation` assigns an annual amount to an existing cost centre.
  Its department is taken from that centre, rather than duplicated.
- `BudgetLine` divides that allocation into approved amounts.
- `BudgetItem` links a line to one catalogue identity, category and school,
  with explicit start/end dates, unit, planned unit cost and maximum quantity.
  Dates can represent a year, term or another interval within the financial year.
- `ItemBudgetReservation` retains the priced request-line snapshot and its
  submission round. Released holds remain as history.
- `PaymentItemAllocation` records the exact share of a confirmed payment
  belonging to a request line and, when present, its item reservation.
- `BudgetUsageAlert` tracks reminder delivery without duplicating notifications.

All amounts are UGX with two decimal places. Quantity limits support three
decimal places. Item allocation equals unit cost times maximum quantity,
rounded half-up to the cent. Item amounts cannot exceed the parent line;
line amounts cannot exceed the cost-centre allocation. Catalogue identities
and codes are referenced, not copied into separate item records per school.

Item periods cannot overlap for the same school, department and catalogue
item. School membership, catalogue availability, category membership, closed
years and excluded payroll entries are checked before submission and again
at publication. Existing aggregate budgets remain valid without item rows.
Imports never silently replace an existing approved annual allocation.

## Accounting

`available = allocated - reserved - spent`

The existing approval workflow takes an early protective hold at the first
financial budget check. It remains held while later approval/delivery stages
are pending. Both Finance validation and Budget Holder approval still apply;
a reservation alone is not approval. Department locking serializes competing
requests; item budget rows are also locked while their limits are checked.

Spent means Finance-confirmed external payments. Delivery verification alone
does not change an unpaid hold into spending. A partial payment replaces the
same amount of the hold; it never deducts twice. Return/rejection releases
unpaid holds. Paid requests cannot be returned or rejected through those actions.

Missing request prices are filled from a uniquely matching approved item
budget at submission or an approval/Finance check. Existing priced lines are
preserved. The source plan is audited, and units must match; requesters do not
have to enter estimates. Unmatched items are never assigned an invented price.

Request-wide payments are split across remaining priced line balances using
largest-remainder cent rounding, with stable line-ID ordering for ties.
Splits sum exactly to the payment and cannot exceed a line's remaining value.
The existing unique transaction reference and locked request make retries
idempotent. No transfer of money is performed by the system.

Requests charge the financial year containing their submission date. Payments
remain charged to that budget even if paid later; reporting uses the actual
payment date. The 3/6/12-month windows are rolling calendar-month intervals
ending today, and report payments linked to each item budget. Historical
payments without an item-budget reservation remain included in department
totals; no item-budget association is invented for them.

## Usage and exceptions

Usage includes reserved and paid amounts. Above 50% is **High usage**; at
100%, or when the quantity ceiling is reached, the budget is **Out of budget**.
An exactly affordable request may consume the remaining allocation. Further
requests exceeding money or quantity limits cannot receive normal approval.

The assigned Budget Holder can refer an insufficient request to independent
Finance exception review without returning it. Normal approval is blocked
while referral is pending. Finance selects a configured exception route; a
fresh approval round starts while earlier decisions/audits remain intact.
Exception routing does not add funds or bypass financial/quantity limits.
Funding must be corrected before the exception can receive financial approval.

The existing `process_approval_rules` / `process_finance_notifications` worker
also sends budget alerts. Schedule it every five minutes or use `--watch`.
Reminders are limited to once per day per holder/item; a transition to exhausted
budget alerts immediately on the next worker cycle. Alert cursors are locked
to prevent duplicate delivery from concurrent worker runs. Offline holders
remain eligible recipients.

## Entry and reporting

The existing upload accepts optional item columns: Item code, Category code,
School code, Start date, End date, Unit, Unit cost, Maximum quantity. All item
fields must be complete together; the catalogue unit can fill a missing unit.
Aggregate rows still use Cost centre code, Budget line and Amount. The upload
template and manual row editor support both, with review before publication.

`GET /api/budget-items/` provides scoped, paginated approved item budgets,
current balances, quantity usage, usage flags and payment windows. Filters:
financial year, budget period (date overlap), school, department, cost centre,
status and search. General users receive no budget access. Holders see owned
centres; Department Heads see their own department; Finance/CFO/admin follow
existing budget visibility. The shared table is used by the holder, Finance
and Department Head budget pages.

## Finance cost-centre budgets

`GET /api/finance/budget-financial-years/` lists the budget financial years (`configuration.FinancialYear`, the model that allocations, budget items and submissions use). It returns `id`, `name`, `start`, `end` and `is_current`, where `is_current` means today's Africa/Kampala date falls inside the year.

`GET /api/finance/cost-centre-budgets/?financial_year={id}` returns one row for every active cost centre, with `id`, `code`, `name`, `department`, `department_name`, `allocated`, `committed`, `spent` and `available`. Amounts are UGX decimal strings, computed in the database. Both routes require `CanAccessFinance`.

- **Allocated:** the cost centre's `BudgetAllocation` amounts for the year.
- **Committed:** approved and ordered purchase requests, counted through their item reservations:
  - It sums the unreleased item reservations under the cost centre's allocation for the year whose request is approved, received, delivered, disputed or verified. These are the statuses the department budget treats as committed.
  - It then subtracts the confirmed payments already attributed to those reservations, and never goes below zero.
  - Submitted requests that are not yet approved, and released reservations, are not committed.
- **Spent:** confirmed payments that `allocate_payment` attributes (through `PaymentItemAllocation`) to item reservations under the cost centre's allocation for the year.
- **Available:** allocated minus committed minus spent. It is negative when a cost centre is overspent.

A year with no allocations or activity returns every active cost centre with zeros. An unknown year is 404, and a missing or non-numeric `financial_year` is 400.
