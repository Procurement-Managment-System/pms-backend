# Budget Holder school scope audit

Branch `feature/budget-holder-school-scope`, from `dev` at `26e519b`. This audit is read-only. The fixes follow in separate commits.

## How a school is represented

| Record | School field | Notes |
| --- | --- | --- |
| `departments.School` | the school itself | `owner` (database column `head_of_school_id`) is the **head of school**. The frontend uses this person as the Budget Holder who approves department proposals (`BudgetHolderDepartmentApprovalsPage`). It is a foreign key, so one user can head several schools. |
| `departments.Department` | `campuses` (many-to-many to `School`) and legacy `campus` (a school name string) | **A department can belong to more than one school.** `campuses` is authoritative. `campus` is used only when `campuses` is empty. |
| `departments.CostCenter` | `campus` (school name string, may be blank) | There is no foreign key to `School`. `owner` is the accountable Budget Holder for the centre's money. |
| `requisitions.Requisition` | `school` (nullable foreign key) | It is optional. Submission does not require it. When it is blank, `approvals.routing.request_school` infers the school from the department only if the department has exactly one school. |
| `departments.DepartmentMembership` | `school` | This is a requester's primary school and department. It decides the school a request is created for. |
| `configuration.BudgetItem` | `school` (foreign key) | Item budgets are per school, then cost-centre line. |

**How a Budget Holder is linked today:** membership of the `Budget Holder` group plus **ownership of an active cost centre** (`CostCenter.owner`). All Budget Holder scoping (`requests_in_holder_scope`, `budget_holder_departments`, `base_approvers`) goes department → cost centre → owner. **School ownership (`School.owner`) is not consulted anywhere in Budget Holder scoping.** Because departments are shared between schools, owning a cost centre in a shared department reaches the other school's requests.

## Budget Holder paths

"Line scope" means `requisitions/budget_holder_scope.py::requests_in_holder_scope`. It requires an owned active centre in the request's department, and then attributes the request through budget holds, dated item plans or the department's allocations. None of these checks compare the request's school with the holder's school.

| Path | How it is scoped now | Can another school leak? |
| --- | --- | --- |
| GET `/api/requisitions/review/` | Line scope, plus the delegate/escalation path through `approval_level_for_user` | **Yes.** Department X at schools A and B, where only holder B owns a centre in X (or the request has no holds or plans and no other owner's allocations): School A's request passes line scope for holder B. |
| GET `/api/requisitions/review/{id}/` | `get_object` (line-scoped for GET by pure holders) then `_can_review` (line scope) | **Yes**, same case. Outside scope it returns 404, but in this case the request is in scope. |
| GET `/api/requisitions/`, `/{id}/`, `/{id}/tracking/` | Line scope for GET by pure holders only | **Yes**, same case. |
| POST approve / return / reject | `get_locked_object` is **not scoped for POST**. The decision is then gated by `approval_level_for_user` → line scope + `get_approvers`. | **Yes**, same case, because line scope admits the request. Outside scope the response is 403/400, not 404, so the request's existence is revealed. |
| POST `/{id}/budget-exception/` | `get_object_or_404(Requisition)` unscoped, then `approval_level_for_user` | **Yes**, same case. Outside scope it returns 403, which reveals existence. |
| GET `/api/budget-holder/budget-overview/` | `budget_holder_departments` (any department with an owned centre), then `department_budget(holder=…)` with **no school** | **Yes.** `holder_budget_totals` falls back to `status_totals(department, school=None)` when no other owner has an allocation in the department. That counts pending, committed and spent amounts for **every school's** requests in the department. |
| GET `/api/requisitions/budget/` | Same `department_budget(holder=…, school=None)` | **Yes**, same totals leak. |
| GET `/api/budget-items/` | `line__allocation__cost_center__owner=user` | **Yes**, if a centre the holder owns carries item budgets for another school (`BudgetItem.school`). |
| GET `/api/budget-holder/purchase-orders/` and `/{id}/` | Orders whose request passes line scope; detail returns 404 otherwise | **Yes**, same request-scope case. |
| Reports and export (`/api/reports/…`) | Department choice from `budget_holder_departments`. Requests and procurement use line scope. Spending uses `department_budget(holder=…)`. Snapshot access is by owned centres. | **Yes.** Requests and procurement rows leak in the same case. Spending totals leak as in the overview. |
| Attachments `/file/` and `/download/` | Shared `get_object` (line-scoped for GET) | **Yes**, same case. |
| GET `/{id}/approval-history/` | `get_object` + `_can_review` | **Yes**, same case. |

## Notifications

| Notification | Where | Who receives it | School-scoped? |
| --- | --- | --- | --- |
| `approval_request` ("Budget action required") | `services.alert_approvers` → `get_approvers` → `base_approvers` | Budget Holder group members who own an active centre in the request's **department**, filtered by line scope, then swapped for active delegates | **No.** The department is not the school. Same leak case as above. Also, a delegate who is a Budget Holder of *another* school is dropped after the swap (the line-scope filter is applied to the delegate, not the principal), so nobody in the school is told and the alert goes to administrators. |
| `approval_overdue` | `alert_approvers(overdue=True)` from `process_finance_notifications` | Same as above | **No**, same as above |
| Escalation ("Approval escalated") and `transfer_approval` | `approvals.routing.escalation_recipients` | **Every active user in `escalate_to_role`** (role alone), with delegates | **No.** If a rule escalates to `Budget Holder`, every Budget Holder in every school is notified and, with `transfer_approval`, becomes an approver. |
| Emergency request alert | `services.notify_emergency_approvers` → `approver_recipients(route)` | **Every active user whose group matches any role on the route** | **No.** On a route with a Budget Holder stage, all Budget Holders of all schools are notified about an emergency request. (Every Department Head is also notified, for the same reason.) |
| Delegation cover | `routing.covered_assignments` | The delegate replaces the principal when the delegation scope is blank/all, or names the request's school | Yes, it follows the principal, apart from the drop described above. |
| Budget usage / exhaustion alerts (`budget_exhaustion`) | `configuration/budget_alerts.py` | The owner of the item's cost centre | **No.** The item's `school` is not compared with the schools the owner heads. |
| Budget exception referral | `budget_exceptions.RequestBudgetExceptionView` | Finance reviewers | Not a Budget Holder recipient. |
| Return, reject and approval notices | `return_requisition`, `reject_requisition`, `approve_requisition` | The requester only | Yes |
| Emails | `requisitions/orders.py`, `sourcing.py`, `suppliers/services.py`, `evaluations/committee_api.py` | Suppliers and committee members only | No email reaches a Budget Holder. The in-app worker is the only Budget Holder channel. |

## Approval limits

`approval_limit_reason(level, total)` returns `None` when `ApprovalLevel.approval_limit` is null, so an unconfigured limit does not block. No other per-role limit source exists. `within_approval_limit` (the approval-matrix early finish) is a separate rule. When no matrix rule exists, it returns `False`, which means "continue the chain", not "block". The existing tests do not prove this at all three stages.

## Fix plan

1. **School of a request**: `requisition.school`. If that is blank, use the department's only school (from `campuses`, or the legacy `campus` name). If the department has several schools, or the school has no head, the request belongs to no Budget Holder. If the department is linked to no school at all (legacy single-school data), keep the existing line scope.
2. **Budget Holder's schools**: schools where `School.owner` is the user. A user who heads two schools sees both.
3. Add the school gate to `requests_in_holder_scope`, and only count other owners' centres in the same school when attributing a request. Every request path, order path, report path and `get_approvers` path inherits this.
4. Pure Budget Holders get 404 on POST actions as well as GET for requests outside their visibility. Visibility includes requests they currently cover as a delegate.
5. Budget totals for a holder are computed per school they head (overview, department budget, spending report). Department choices are limited to departments of their schools.
6. Notifications: filter principals by school before applying delegation cover. Scope Budget Holder role escalation and emergency recipients the same way. Send item alerts only when the centre owner heads the item's school.
7. Add tests proving that an unconfigured approval limit does not block the Department Head, Budget Holder or Finance stage.

## Outcome

| Commit | Area |
| --- | --- |
| `56a851f` | Seeing: school gate in `requests_in_holder_scope`; per-school budget totals (`holder_department_budget`) for the overview, department budget and spending report; department choices and budget items limited to the holder's schools. |
| `52b1ad4` | Acting: decisions and budget-exception referral load the request through the holder scope, so another school's request returns 404. |
| `d3eea83` | Receiving: school scope is checked on the principal before delegation cover. Budget Holder role escalation, emergency alerts and item usage alerts are school-scoped. Delegates can open the requests they currently cover. |
| `7575407` | Approval limits: tests prove an unconfigured limit does not block the Department Head, Budget Holder or Finance stage. |

The full suite grew from 1,521 to 1,548 tests, all passing. `requisitions/test_budget_holder_school_scope.py` holds the new tests.

Existing tests changed in two ways: fixtures now make the holder the head of the request's school, and actions by an out-of-scope holder now expect 404 instead of 403.

### Rules now in force

- A request without a recorded school, in a department shared by several schools, is visible to no Budget Holder. Its approval alert falls back to administrators. The exception is a holder who heads every one of that department's schools.
- In a shared department, a cost centre must name its school (`CostCenter.campus`) to count towards a school's allocation. Unlabelled centres count only in single-school departments.
- A department linked to no school keeps the previous cost-centre scope.
- Seeing a request still requires owning an active cost centre in its department, as well as heading its school.
