# Sage 300 mock server

`sage_mock` is a local HTTPS stand-in for the Sage 300 Web API, for development and tests.
It is not a verified copy of Sage: it answers the calls GreenHill makes, in the shape
GreenHill expects. Check against a real Sage test company before go-live.

## Run it

```bash
cd pms-backend
../.venv/bin/python -m sage_mock            # https://localhost:8443/Sage300WebApi
```

On first start it creates a local CA and a localhost certificate in `sage_mock/.certs/`
(needs `openssl`; the folder is git-ignored). It then prints the settings to put in
`pms-backend/.env`:

```
SAGE_300_API_URL=https://localhost:8443/Sage300WebApi
SAGE_300_COMPANY=GHMOCK
SAGE_300_USERNAME=mock
SAGE_300_PASSWORD=mock-password
SAGE_300_CA_BUNDLE=/…/pms-backend/sage_mock/.certs/ca.pem
# optional: push verified GRNs to the mock
SAGE_ENABLED=True
SAGE_CLIENT_CLASS=stores.sage_mock_client.MockSage300GrnClient
```

Restart pms-backend after changing `.env`. Then:

- Procurement → Supplier Management → **Sync with Sage** previews the mock's vendors and datasets.
- `python manage.py check_sage_300 suppliers` (or `items`, `invoices`, …) checks the connection.
- With the GRN client enabled, verifying a goods receipt pushes it to the mock and the record shows
  as **Synced** in the Store Manager's Sage queue. `python manage.py sync_pending_grns` retries the rest.

## Options

| Flag | Default | Use |
| --- | --- | --- |
| `--port` / `--host` | `8443` / `127.0.0.1` | Where to listen |
| `--company`, `--username`, `--password` | `GHMOCK`, `mock`, `mock-password` | Expected company and basic-auth credentials |
| `--data FILE` | `sage_mock/data.json` | Collections to serve: `{"AP/APVendors": [ {...}, ... ], ...}` |
| `--page-size N` | `50` | Rows per page before `@odata.nextLink` (use 2 to exercise paging) |
| `--fail RESOURCE=STATUS` | none | Answer a resource with an error, e.g. `--fail AP/APVendors=503`. Repeatable |

Data lives in memory: pushed GRNs (`PO/POReceipts`, also listed in `PO/POGetReceipts`) are lost on restart.
A repeated push with the same `Idempotency-Key` (the GRN number) returns the first receipt.

## What it serves

`GET /Sage300WebApi/v1.0/-/<COMPANY>/<resource>` with `$select`, `$top`, `$skip` for every collection in the
data file: `AP/APVendors`, `IC/ICItems`, `GL/GLAccounts`, `GL/GLSegmentCodes`, `PO/POPurchaseOrders`,
`PO/POGetReceipts`, `AP/APPostedDocuments`, and `PO/POReceipts`. `POST` is accepted only on `PO/POReceipts`.
Wrong credentials give 401; an unknown company or resource gives 404.

## The mock GRN client

`stores.sage_mock_client.MockSage300GrnClient` sends a verified GRN as a guessed Sage PO-receipt body. The
field mapping has not been checked against real Sage, so the client refuses any host other than this machine.
A production GRN client still has to be written against a real Sage 300 test company.

## Tests

`sage_mock.testing.running_mock()` starts the mock on a free port inside a test and returns settings for
`override_settings`. See `core/test_sage_mock.py` and `stores/test_sage_mock_client.py`.
