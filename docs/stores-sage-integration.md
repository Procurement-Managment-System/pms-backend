# SAGE sync queue

PMS is the source of truth for stock until SAGE is connected. The first
verification of a goods receipt note (GRN) saves a pending SAGE sync record
in the same transaction as the receipt and stock movements. The GRN number is
the unique idempotency key. Only receipts verified after this queue is installed
are enqueued by verification.

A configured client is called after that transaction commits. Attempts and
errors are recorded on the outbox row, and a failed attempt leaves the receipt
verified. An attempt holds the outbox row lock until it finishes, so retries
and manual completion are serialized. If the process stops mid-attempt, the
database rolls back the attempt and a retry submits the same idempotency key.
The client must enforce that key at the external boundary. Synced records are
excluded from retries.

## Payload version 1

Each snapshot stores the GRN number, Kampala verification date, PO number,
supplier name, registration number, tax ID, department, and currency. Each
line stores its item name, catalogue code when available, unit, ordered,
accepted and rejected quantities, and unit price and line amount strings from
the PO snapshot. The totals include the quantities for the exported lines,
the full PO total, and the accepted amount computed from received quantities
accepted at the PO unit prices. Supplier identifiers and catalogue codes are
captured at verification. Exports and retries reuse that snapshot.

## Manual entry

1. List records at `GET /api/stores/sage-sync/`, optionally filtering by
   `status` or `receipt_number`. Retrieve a single payload at
   `GET /api/stores/sage-sync/{id}/`.
2. Export at `GET /api/stores/sage-sync/export/?format=csv` or use
   `format=json`. The default status is `PENDING`. Supply `status=FAILED`
   to export failed records. CSV has one row per receipt line. JSON preserves
   each full payload.
3. After entering a GRN in SAGE, a Store Manager posts its
   `external_reference` and optional `note` to
   `POST /api/stores/sage-sync/{id}/mark-synced/`. A successful manual mark
   records who performed it and when. Only pending and failed records can be
   marked. Exports and marks are audited.

## Connecting an API later

Implement `stores.sage.SageClient.push_grn(payload, idempotency_key)` and return
the external reference only after SAGE acknowledges the receipt. Raise an
exception for a failed attempt. Set the environment variables
`SAGE_ENABLED=True` and `SAGE_CLIENT_CLASS` to the implementation's dotted class
path. The class is instantiated without arguments. With the integration disabled
or the class path unset, records remain pending with no attempts.

A Store Manager can retry through `POST /api/stores/receipts/{id}/sage/retry/`.
Operators can run `python manage.py sync_pending_grns` from the backend to
retry all pending and failed records. Use a bounded timeout in the future
client, since each push holds the record lock.

Confirm these details with the SAGE administrator before implementing a client.

- SAGE product and version
- API type and authentication mechanism
- Purchase receipt endpoint and field mapping
- Duplicate detection and idempotency support
- Error responses and retry semantics
- Test environment and credentials
