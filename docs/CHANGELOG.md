# Backend changelog

## 2026-12-26 (EAT)

- #36: Catalogue publication and suggestion decisions are restricted to eligible Finance/Finance Officer accounts; SSO requires a current Finance grant. CFO legacy requisition work is unchanged. Non-Finance catalogue delegates cannot receive or act on publication requests.
- #36: Notification list/detail/read/open/read-all share the same scope filter, keeping catalogue alerts and active legacy requisition action alerts out of unauthorized accounts. Verified General User, Approver, CFO, requester, Finance and role revocation cases.
- #38: The existing periodic notification worker reconciles pending catalogue reviewer, school/shop approver and higher-approval stages using their current eligible recipients and original deduplication keys. Late staffing receives alerts on the next worker cycle; obsolete action alerts are resolved and hidden, and reopened stages reappear unread. No database schema or deployment changes.
- Tested on isolated PostgreSQL with dummy records: 151 tests passed (notification, catalogue, routing, catalogue workflow, lifecycle and queue serializer regression). External Auth propagation and hosted browser UAT remain unverified.
- Workflow queue responses now include the existing requisition `is_emergency` and `request_type` fields, without broadening queue visibility or modifying procurement behavior. Authorized and unrelated-user API access covered by the same passing suite.
