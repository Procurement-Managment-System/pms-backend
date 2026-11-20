# Requester delivery from goods receipts

Verifying a receipt updates the purchase order's receiving status. A partially
received order leaves the requisition alone. For a fully received order, the
service locks the purchase order and requisition and applies these rules.

| Requisition state | Outcome |
| --- | --- |
| APPROVED | Run the existing receiving transition, then record a delivery. |
| RECEIVED | Record a delivery. |
| DELIVERED, VERIFIED, DISPUTED | Skip delivery recording. |
| DRAFT, SUBMITTED, RETURNED_FOR_REVISION, REJECTED | Skip because the manual receiving rules require approval. |
| Any state with a delivery already recorded | Keep the existing delivery. |

The delivery uses the receipt verifier and verification timestamp. The requester
gets the existing delivery notification and can confirm delivery or report a
problem. The automatic path suppresses the intermediate receiving notification
because both transitions happen together. The manual receiving endpoint still
sends its receiving notification.

The transition and delivery share a savepoint. If either fails, verification
and stock posting can still succeed. The response and receipt audit event
include `delivery_recorded`, `requisition_transitioned`, and `delivery_reason`.
Repeated verification returns the saved outcome.

Run `python manage.py record_pending_deliveries` from the backend directory to
revisit fully received orders without a delivery. The command uses the latest
verified receipt's verifier and timestamp, skips orders without a recorded
verifier, and prints processed, recorded, and skipped counts with reasons.
Re-running the command is safe.
