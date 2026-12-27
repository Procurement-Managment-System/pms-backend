# Backend changelog

## 2026-12-27 — UAT 22 December fixes

- **Awards above the approved amount** (UAT §6, §8: the Tobias UGX 180,000 contract). Quotes above the estimate are accepted. An award above the approved amount is flagged `PENDING` and Finance is notified; it cannot be finalized until Finance approves the higher amount (`POST /api/requisitions/solicitations/<id>/awards/<id>/budget-revision/`, queue at `GET /api/requisitions/awards/budget-revisions/`). Orders, contracts and catalogue fulfilment are then checked against the approved award amount (`requisitions/award_budget.py`). Migration `0068_award_budget_revision`.
- **Finance step for catalogue requests** (UAT §2, §4). After the school or shop approver, a catalogue request goes to Finance (an existing active `Finance` approval level, or a new "Finance budget check" level) before Procurement. `CATALOGUE_FINANCE_STEP=False` turns it off; deactivating the Finance level skips it too. Procurement and the requester are notified when the request reaches Procurement.
- **Who holds the request** (UAT §2). `current_holder` on request details and the catalogue queue: stage, role, names and next action, from review to payment (`requisitions/holder.py`).
- **Reviewers get no prices; approvers see the budget** (UAT §1). Catalogue requests hide line prices and totals from people who only review (`prices_hidden`); approvers get the school or shop budget beside the request total (`catalogue_workflow.budget`).
- **Award outcome emails** (UAT §6). Finalizing an award emails the winner and each unsuccessful bidder; failures are reported to Procurement in the app (`requisitions/award_emails.py`).
- **One post-award document** (UAT §8). Finalizing an award records `next_document` (purchase order or contract; goods must use a purchase order). That one document covers every line; the other is refused. Older awards keep the split for mixed requests. Migration `0069_award_next_document`.
- **Committee justification** (UAT §7). A member cannot submit until every technical score has a comment.
- **GreenHill contract template** (UAT §8). Procurement uploads GreenHill's Word contract with `{{placeholders}}` (`GET/POST /api/contracts/templates/`). `GET /api/contracts/<id>/export/` fills it from the contract and returns an editable .docx to review before dispatch. Without a template it returns a plain GreenHill service contract. Each export is recorded on the contract (`contracts/templates.py`). Migration `contracts.0006_contract_template`.
- **Supplier RFQ form** (UAT §5). The printable PDF and Word RFQ now lead with the submission deadline and the delivery place. They end with response steps, terms and a signature and stamp block. Continuation pages no longer repeat an empty item table.
- **Audit trail export** (UAT §10). `GET /api/audit/requests/<id>/history/export/` returns the full trail of a request and its follow-on requests as a CSV file, oldest first. The export itself is audited. See `docs/troubleshooting-missing-requests.md` for the step-by-step guide to a request someone cannot see.
- **Request for any school or shop.** New permissions `pms.request.all_schools` (default for Head of Admin, Rector, Finance and the CFO) and `pms.request.all_shops` (default for the General Manager and Operations Manager). Holders see every active school, or every shop, in the request form after their linked places, and may submit for it; the catalogue follows the chosen place. The roles still sign in before Auth grants the new codes. Push them with `python manage.py sync_authorization`.
- Verification: new tests in `requisitions/test_award_budget_revision.py`, `requisitions/test_catalogue_workflow.py` (Finance step, holder, prices, budget) and `evaluations/test_committee_email.py`. The full suite passes apart from the 15 tests that already failed before these changes.

## 2026-12-26 (EAT)

- Use the verified Green Hill Auth `google_picture` claim for SSO profile images at sign-in and periodic recheck; do not reuse PMS-local or uploaded Auth avatars for staff. Keep supplier/local account photos unchanged; absence of a verified Google picture yields initials.

- Include the authenticated account’s stored profile image URL in its session identity response, including restrictive roles. No permissions or account-editing access changed.

- Documentation refresh: reconcile the backend handoff with current SSO routes, disabled-by-default open access and role-scoped notification reconciliation. Use current URL registrations, permissions and tests as the integration source of truth. No runtime or deployment changes.

- #36: Catalogue publication and suggestion decisions are restricted to eligible Finance/Finance Officer accounts; SSO requires a current Finance grant. CFO legacy requisition work is unchanged. Non-Finance catalogue delegates cannot receive or act on publication requests.
- #36: Notification list/detail/read/open/read-all share the same scope filter, keeping catalogue alerts and active legacy requisition action alerts out of unauthorized accounts. Verified General User, Approver, CFO, requester, Finance and role revocation cases.
- #38: The existing periodic notification worker reconciles pending catalogue reviewer, school/shop approver and higher-approval stages using their current eligible recipients and original deduplication keys. Late staffing receives alerts on the next worker cycle; obsolete action alerts are resolved and hidden, and reopened stages reappear unread. No database schema or deployment changes.
- Tested on isolated PostgreSQL with dummy records: 151 tests passed (notification, catalogue, routing, catalogue workflow, lifecycle and queue serializer regression). External Auth propagation and hosted browser UAT remain unverified.
- Workflow queue responses now include the existing requisition `is_emergency` and `request_type` fields, without broadening queue visibility or modifying procurement behavior. Authorized and unrelated-user API access covered by the same passing suite.
- #36: Catalogue & categories configuration proposals now resolve current independent Finance reviewers instead of trusting stale stored reviewer assignments. The existing cover rules for school/department, cost centre, and budget approvals are unchanged. Catalogue configuration inbox, assigned queue and review endpoint reject revoked grants and wrong roles. The 262-test expanded regression run had only a test fixture ID-type mismatch; after correcting that assertion, the dedicated configuration regression passed. The earlier full-suite attempt was stopped after 526 passing tests to add this security correction.


## 2026-12-26

- Avoid repeating identical successful directory snapshots within 60 seconds; preserve user-specific authorization and membership checks.
