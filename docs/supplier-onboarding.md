# Supplier onboarding

Procurement can invite a supplier from the supplier directory or enter an
unregistered email while preparing an RFQ. Both paths create a registration
invitation. The RFQ path also records which RFQ the supplier may be invited
to after approval.

The invitation email includes a personal registration link. Opening it shows
the invited email and optional company name. The applicant requests a
verification code at that email address, then submits the company details and
password with the code. The verification code still expires after ten minutes.
Successful registration consumes the link, creates a pending supplier with
an enabled account, and alerts the inviting officer in the app. The supplier
can sign in to complete their profile and upload documents.

A link expires after 14 days by default. Procurement can resend a pending or
expired invitation, which replaces the old link, or revoke a pending
invitation. If the invitation email fails, the record is kept and the create
or resend response includes a link the officer can copy and share privately.

Approval makes the supplier active. If a linked RFQ is published, open and
unarchived, the existing RFQ delivery process issues a separate response link
after approval. The inviting officer receives an in-app update. For an RFQ
that is still a draft, the supplier becomes selectable when Procurement
publishes it. A closed or archived RFQ gets no new invitation. Publication
still requires the configured minimum of active suppliers.

## Routes

| Method and path | Access | Purpose |
|---|---|---|
| `GET /api/suppliers/invitations/` | Procurement and authorised read-only auditors | Paginated invitations, newest first. Filter with `status`, `solicitation` or `q`. No link or token is returned. |
| `POST /api/suppliers/invitations/` | Procurement write access | Create from `email`, optional `company_name` and optional `solicitation` ID. Returns the invitation, `link` and `email_sent`. |
| `POST /api/suppliers/invitations/{id}/resend/` | Procurement write access | Rotate the link, renew its expiry, and return `link` and `email_sent`. |
| `POST /api/suppliers/invitations/{id}/revoke/` | Procurement write access | Revoke a pending invitation. |
| `GET /api/suppliers/register/invitation/{token}/` | Public, registration throttle | Return only `email` and `company_name` for a valid pending invitation. An expired, revoked, used or invalid link returns the same 404. |
| `POST /api/suppliers/register/request-code/` | Public, registration throttle | Request the existing code with `email` and `invitation_token`. |
| `POST /api/suppliers/register/verify/` | Public, registration throttle | Submit the existing registration fields and code with `invitation_token`. |

The list includes the inviting officer, `email_sent_at`, the registered
supplier status, and the linked RFQ invitation delivery state when there is
one. Existing supplier or user emails and duplicate unexpired pending
invitations return 409. An existing pending invitation should be resent.

Supplier document and review endpoints, rejection, account linking and the RFQ
response endpoints use their existing contracts.

## Settings

- `SUPPLIER_INVITATION_VALID_DAYS` defaults to 14.
- `SUPPLIER_REGISTRATION_INVITATION_REQUIRED` defaults to true. Turning it
  off restores open public code registration as a compatibility measure.
- `FRONTEND_URL` must be the public frontend origin. Registration links
  append `/?supplierOnboarding=<token>` to that origin.
- Use the deployment's configured `EMAIL_BACKEND` and
  `DEFAULT_FROM_EMAIL`. Invitation mail uses Django's normal transport.

## Remaining manual creation path

The staff `POST /api/suppliers/` still creates suppliers. Retiring it is
blocked because existing tests explicitly require successful creation and
validation on that route. Complete that change before relying on an
invitation-only policy for staff-created suppliers. Django admin, seeds and
test helpers were outside the retirement scope.
