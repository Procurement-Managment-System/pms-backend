# Board Member API

All routes below are under `/api/evaluations/`. They require an authenticated internal user with an active `evaluations.BoardMember` profile. Staff administrators are permitted by the existing Board permission. Board decisions are blocked for the requester and are accepted only while a configured Board/Committee approval level is pending.

## Dashboard and package review

- `GET board/requisitions-for-review/?page=1&page_size=20&status=SUBMITTED` returns the paginated Board queue. Response fields follow DRF pagination (`count`, `next`, `previous`, `results`) plus `summary` (`total`, `by_status`, `exceptions`). Each result includes id, title, status, department, requester, total, submitted/required dates, Board stage, active Board assignment options, and `deadline`. The deadline uses the existing approval escalation rule and reminder setting; it is `null` if there is no submission timestamp.
- `GET board/requisitions/{id}/` returns request details, line items, current stage, estimated total, requisition documents, associated solicitation and submitted supplier quotes (when present), and an associated purchase order (when present).
- `GET board/requisitions/{id}/documents/{attachment_id}/download/` streams a private supporting document and records the view in the audit log.
- `GET board/requisitions/{id}/quotes/{quote_id}/documents/{attachment_id}/download/` streams a quote document only when it belongs to that requisition's solicitation and the requisition is currently at a Board stage.

## Decisions and history

- `POST board/requisitions/{id}/decision/` accepts `{"decision":"approved|rejected|clarification", "comment":"..."}`. Rejection and clarification require a nonblank comment. Approval records a `RequisitionReview` and advances the existing configured workflow. Rejection uses the existing terminal rejection outcome. Clarification uses the existing return-for-revision workflow, which routes the item to its requester. All decisions are atomic and audited; a second or stale decision returns 400 because the Board stage is no longer pending.
- `GET board/requisitions/{id}/history/` returns the Board-stage review decisions and matching audit transitions, with actor, timestamp, comment/details, and stage.
- `GET board/exceptions/?page=1&page_size=20` lists exception-authorized requisitions on an existing workflow route marked `is_exception_path` that are currently at a Board/Committee stage.
- `POST board/exceptions/{id}/decision/` uses the same decision body and validation, and is limited to records in that exception queue.

## Reports and notifications

- `GET board/reports/?date_from=YYYY-MM-DD&date_to=YYYY-MM-DD&status=SUBMITTED` returns Board decisions (up to 1,000 newest), the applied filters, generated timestamp, and counts for approvals/rejections. Invalid dates return 400 with a field error.
- `GET board/notifications/?page=1&page_size=20` returns only the current Board member's Board attention/decision alerts. Existing `/api/notifications/{id}/read/` and `/api/notifications/{id}/open/` endpoints provide read/open handling and remain scoped to the recipient.

## Errors and governance notes

- 401: authentication is required. 403: active Board membership is required, the user is the requester, or the item is outside the Board stage. 404: the item/attachment does not exist. 400: invalid decision, missing required comment, invalid date filter, stale decision, or a configured workflow validation failure.
- The repository defines no separate Board SLA; dashboard deadlines follow the existing approval escalation/reminder settings. It defines an exception path and Board stages but no separate Board exception policy; therefore exception decisions are allowed only when the configured exception route itself has reached a Board/Committee stage. Clarification returns to the requester because that is the existing supported revision route; returning to a different team/stage requires an organization workflow policy and configuration change.
- Board attention alerts use existing notification records. They are created when approval routing alerts a Board stage and reconciled when the Board queue is read; they are deduplicated per requisition submission round and workflow level. Audit records use the append-only `AuditLog` model; no Board-specific schema migration is needed.
