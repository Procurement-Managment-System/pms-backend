# Production readiness progress

Branch: `feature/production-readiness`, created locally from `dev` at `02455ea`. Never pushed.

## Step 0

- Started from a clean `dev` at `02455ea`.
- Step 0b: the purchase order dispatch email fix existed only on the local `feature/prod-hardening`. `git log --reverse --no-merges dev..feature/prod-hardening` listed one commit, `5ced913 fix(orders): require configured email transport for dispatch` (core/email.py, requisitions/orders.py, its test in suppliers/tests.py, and requisitions/sourcing.py switching to the same shared helper with unchanged behavior). Cherry-picked as `d050031`.
- Baseline after the cherry-pick: full suite 1372 tests OK. `spectacular --validate`: 88 warnings (84 unique), 183 errors (32 unique).

## Tasks

| ID | Task | Status | Commits | Notes |
| --- | --- | --- | --- | --- |
| P1 | Authorised attachment downloads | DONE | `b164740`..`3422c54` | Three download routes, shared helper, quote attachment lists with download URLs. |
| P2 | Production hardening | TODO | | |
| P3 | Store Manager purchase requests | TODO | | |
| P4 | Operations and configuration | TODO | | |
| P5 | Budget Holder purchase orders | TODO | | |
| P6 | Finance cost-centre budgets | TODO | | |
| P7 | Audit log immutability | TODO | | |
| P8 | End-to-end lifecycle test | TODO | | |
| P9 | Backend handoff document | TODO | | |

## P1 inspection and notes

- Models and storage: `RequisitionAttachment.file` uses the default `FileSystemStorage`; `SupplierQuoteAttachment.file`, payment evidence, supplier documents and discrepancy photos use `FileSystemStorage(location=PRIVATE_MEDIA_ROOT)`. `MEDIA_ROOT` equals `PRIVATE_MEDIA_ROOT` (default `private_media/`, production `/app/private_media` on a named Docker volume).
- Serving: `MEDIA_URL` is not set and `core/urls.py` has no `static()` or `serve` route. WhiteNoise serves only `STATIC_ROOT`. Raw upload URLs are therefore **not publicly reachable** through Django. Caddy configuration is not in this repository and could not be checked.
- Serializer fields: `RequisitionAttachmentSerializer` already exposed `file` and `download_url` pointing to the authorised `requisitions/{id}/attachments/{attachment_id}/file/` route. `FinanceDocumentVerificationSerializer` exposes the model `file` field (a relative storage name, not reachable) and now also `download_url`. Quote attachments were not listed in any response before.
- Existing route kept: `GET /api/requisitions/{id}/attachments/{attachment_id}/file/` (inline preview for PDF and images). Its behavior, `download_url` value and tests are unchanged so the frontend previews keep working.
- New: `core/files.py` `private_file_response` (attachment disposition with a sanitized, RFC 5987 encoded name, allowlisted content type else `application/octet-stream`, `nosniff`, `private, no-store`, missing file 404). The supplier document download views were left unchanged.
- New routes: `GET /api/requisitions/{id}/attachments/{attachment_id}/download/` (same permission classes and the same `RequisitionAccessMixin` visibility as the detail and file views); `GET /api/suppliers/me/quotations/{quotation_id}/attachments/{attachment_id}/download/` (`IsActiveSupplier`, own quotations, others 404); `GET /api/requisitions/solicitations/{id}/quotes/{quote_id}/attachments/{attachment_id}/download/` (`CanAccessProcurement` plus the same closing and opening gate as the quotes list, audited as VIEW).
- Evaluators: committee members use token links whose payload has no attachments, and bid evaluation routes do not list quote attachments, so no evaluator download was added. The staff route allows exactly the roles of `SolicitationQuotesView`.
- `attachments` (with `download_url`) added to the supplier portal quotation list and detail and to the Procurement quotes list.
