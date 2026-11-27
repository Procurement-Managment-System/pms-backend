# Email polish progress

Baseline on local PostgreSQL with in-memory email: 1,590 tests, 30 failures and 8 errors.
The sorted baseline test IDs are in `/tmp/baseline-failures.txt`.

| Task | Status | Commits | Notes |
|---|---|---|---|
| E1 | DONE | `5b5d19c`, `fa9999c` | 1,593 tests, same 38 baseline failures/errors. Existing locmem behavior preserved. |
| E2 | DONE | `7153c1d`, `2497514` | 1,596 tests, same 38 baseline failures/errors. Kampala midnight and PDF text verified. |
| E3 | DONE | `2a71546`, `7a1360f` | 1,598 tests, same 38 baseline failures/errors. Copy and attachment tests passed. |
| E4 | DONE | `f6d92d0` | 1,598 tests, same 38 baseline failures/errors. Django check clean and no migration drift. |
