# Production readiness progress

Branch: `feature/production-readiness`, created locally from `dev` at `02455ea`. Never pushed.

## Step 0

- Started from a clean `dev` at `02455ea`.
- Step 0b: the purchase order dispatch email fix existed only on the local `feature/prod-hardening`. `git log --reverse --no-merges dev..feature/prod-hardening` listed one commit, `5ced913 fix(orders): require configured email transport for dispatch` (core/email.py, requisitions/orders.py, its test in suppliers/tests.py, and requisitions/sourcing.py switching to the same shared helper with unchanged behavior). Cherry-picked as `d050031`.
- Baseline after the cherry-pick: full suite 1372 tests OK. `spectacular --validate`: 88 warnings (84 unique), 183 errors (32 unique).

## Tasks

| ID | Task | Status | Commits | Notes |
| --- | --- | --- | --- | --- |
| P1 | Authorised attachment downloads | TODO | | |
| P2 | Production hardening | TODO | | |
| P3 | Store Manager purchase requests | TODO | | |
| P4 | Operations and configuration | TODO | | |
| P5 | Budget Holder purchase orders | TODO | | |
| P6 | Finance cost-centre budgets | TODO | | |
| P7 | Audit log immutability | TODO | | |
| P8 | End-to-end lifecycle test | TODO | | |
| P9 | Backend handoff document | TODO | | |
