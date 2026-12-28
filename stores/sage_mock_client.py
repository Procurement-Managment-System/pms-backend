"""A GRN client for the local Sage 300 mock (python -m sage_mock). Development only.

The receipt body below is GreenHill's guess at a Sage PO receipt. It has not been
checked against a real Sage 300 server, so this client refuses any host but the
local machine. A production client must be written and tested against Sage itself.
"""

import json
from urllib.parse import urlsplit

import requests

from core.sage_300 import Sage300Error, configure_session, resource_endpoint

from .sage import SageClient

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
RECEIPT_RESOURCE = "PO/POReceipts"


def receipt_body(payload):
    return {
        "PurchaseOrderNumber": payload["po_number"],
        "Reference": payload["grn_number"],
        "Description": f"GreenHill GRN {payload['grn_number']}",
        "ReceiptDate": payload["verified_date"],
        "VendorName": payload["supplier_name"],
        "ReceiptCurrency": payload["currency"],
        "Lines": [
            {
                "ItemNumber": line["catalogue_code"],
                "ItemDescription": line["item_name"],
                "UnitOfMeasure": line["unit"],
                "QuantityReceived": line["accepted_qty"],
                "QuantityRejected": line["rejected_qty"],
                "UnitCost": line["unit_price"],
            }
            for line in payload["lines"]
        ],
    }


class MockSage300GrnClient(SageClient):
    def push_grn(self, payload, idempotency_key):
        endpoint = resource_endpoint(RECEIPT_RESOURCE)
        if urlsplit(endpoint).hostname not in LOCAL_HOSTS:
            raise Sage300Error("The mock GRN client only talks to a Sage mock on this machine.")
        # Round-trip through JSON so Decimal or date values in older payloads still serialize.
        body = json.loads(json.dumps(receipt_body(payload), default=str))
        with requests.Session() as session:
            configure_session(session)
            response = session.post(
                endpoint, json=body, headers={"Idempotency-Key": idempotency_key},
                timeout=(4, 15), allow_redirects=False,
            )
        if response.status_code not in (200, 201):
            raise Sage300Error(f"Sage returned HTTP {response.status_code} for GRN {payload['grn_number']}.")
        reference = response.json().get("ReceiptNumber")
        if not isinstance(reference, str) or not reference.strip():
            raise Sage300Error("Sage did not return a receipt number.")
        return reference
