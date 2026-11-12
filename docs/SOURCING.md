# Competitive sourcing documents

In **Sourcing & RFQs**, choose **Create Sourcing**, select approved requests,
and choose one combined document or a separate document per request. A combined
document preserves each request as its own lot. Select an active sourcing rule
whose value band covers the combined estimate, then enter the closing date,
instructions and suppliers. Review and download the PDF or Word document before
publishing. Drafts can be reopened or discarded; publishing fixes the contents.

The same document service supports RFQs, RFPs and restricted/open tender routes.
Tender responses remain sealed until the closing and opening times. Open tender
distribution currently emails all active registered suppliers with email
addresses; it does not publish an anonymous public tender notice.

Only explicitly selected supporting files are shared. Supplier documents exclude
internal estimates. Each supplier receives a PDF and a private browser link for
one response. Procurement can view responses from the document register after
closing. Purchase orders and receipts are separate workflows.

## Outgoing email

Set these values in the backend `.env` using the chosen email provider, then
restart the backend:

```dotenv
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=your-provider-smtp-host
EMAIL_PORT=587
EMAIL_HOST_USER=your-sending-account
EMAIL_HOST_PASSWORD=your-provider-secret
EMAIL_USE_TLS=True
DEFAULT_FROM_EMAIL=your-approved-sending-address
FRONTEND_URL=http://127.0.0.1:5173
```

Use the publicly reachable frontend address for `FRONTEND_URL` when inviting
suppliers outside this computer. Keep credentials in `.env`, outside Git.
Console, dummy and file email backends do not count as delivery. Failed sends
remain visible and can be retried after configuration; successful invitations
are not sent again by retry.

## Validation

`python manage.py test requisitions.tests.SolicitationTests requisitions.tests.CombinedSourcingTests requisitions.tests.SingleSourcePurchaseTests`

Frontend browser checks are in `scripts/check-sourcing-workspace.mjs`. They use
intercepted fixtures and do not publish real documents or send supplier emails.
