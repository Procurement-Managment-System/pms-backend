from abc import ABC, abstractmethod
from copy import deepcopy
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.module_loading import import_string

from audit.models import AuditLog
from audit.services import record_audit
from configuration.services import ORGANISATION_TIME_ZONE

from .models import SageSyncRecord


NOT_CONFIGURED = "SAGE integration is not configured; export or mark manually"
RETRYABLE_STATUSES = (SageSyncRecord.Status.PENDING, SageSyncRecord.Status.FAILED)


class SageNotConfigured(Exception):
    pass


class SageStatusConflict(Exception):
    pass


class SageClient(ABC):
    @abstractmethod
    def push_grn(self, payload, idempotency_key):
        """Return the external reference for the given idempotency key."""


class NullSageClient(SageClient):
    def push_grn(self, payload, idempotency_key):
        raise SageNotConfigured(NOT_CONFIGURED)


def get_sage_client():
    if not settings.SAGE_ENABLED or not settings.SAGE_CLIENT_CLASS:
        return NullSageClient()
    return import_string(settings.SAGE_CLIENT_CLASS)()


def build_grn_payload(receipt):
    stored = SageSyncRecord.objects.filter(receipt=receipt).values_list("payload", flat=True).first()
    if stored is not None:
        return stored

    order = receipt.purchase_order
    supplier = order.supplier
    snapshot = {line["requisition_item"]: line for line in order.lines}
    lines = []
    for line in receipt.lines.select_related("catalogue_item").order_by("pk"):
        commercial = snapshot[line.po_line_key["requisition_item"]]
        lines.append({
            "item_name": line.item_name,
            "catalogue_code": line.catalogue_item.code if line.catalogue_item_id else None,
            "unit": line.unit,
            "ordered_qty": line.ordered_qty,
            "accepted_qty": line.accepted_qty,
            "rejected_qty": line.rejected_qty,
            "unit_price": commercial["unit_price"],
            "line_amount": commercial["total"],
        })
    return {
        "grn_number": receipt.number,
        "verified_date": receipt.verified_at.astimezone(ORGANISATION_TIME_ZONE).date().isoformat(),
        "po_number": order.reference,
        "supplier_name": order.supplier_name,
        "supplier_registration_number": supplier.registration_number,
        "supplier_tax_id": supplier.tax_id,
        "department": order.department_name,
        "currency": order.currency,
        "lines": lines,
        "totals": {
            "ordered_qty": sum(line["ordered_qty"] for line in lines),
            "accepted_qty": sum(line["accepted_qty"] for line in lines),
            "rejected_qty": sum(line["rejected_qty"] for line in lines),
            "po_total": format(Decimal(order.total), "f"),
            "accepted_amount": format(sum(
                (Decimal(line["unit_price"]) * line["accepted_qty"] for line in lines), Decimal(0),
            ), "f"),
        },
    }


def enqueue_verified_receipt(receipt):
    configured = settings.SAGE_ENABLED and settings.SAGE_CLIENT_CLASS
    record = SageSyncRecord.objects.create(
        receipt=receipt,
        idempotency_key=receipt.number,
        payload=build_grn_payload(receipt),
        last_message="" if configured else NOT_CONFIGURED,
    )
    if configured:
        transaction.on_commit(lambda: attempt_grn_sync(record.pk), robust=True)
    return record


@transaction.atomic
def attempt_grn_sync(record_id, *, client=None, request=None):
    # The row lock serializes retries and manual marking. On process death the
    # transaction rolls back and the same external idempotency key is reused.
    record = SageSyncRecord.objects.select_for_update().get(pk=record_id)
    if record.status not in RETRYABLE_STATUSES:
        raise SageStatusConflict("Only pending or failed records can be synced.")

    attempted_at = timezone.now()
    try:
        if client is None:
            client = get_sage_client()
        if isinstance(client, NullSageClient):
            raise SageNotConfigured(NOT_CONFIGURED)
        record.status = SageSyncRecord.Status.IN_PROGRESS
        record.save(update_fields=["status", "updated_at"])
        reference = client.push_grn(deepcopy(record.payload), record.idempotency_key)
        if not isinstance(reference, str) or not reference.strip() or len(reference.strip()) > 255:
            raise ValueError("SAGE client must return a valid external reference.")
    except SageNotConfigured:
        raise
    except Exception as exc:
        record.status = SageSyncRecord.Status.FAILED
        record.last_error = str(exc) or type(exc).__name__
        record.last_message = "SAGE sync failed."
    else:
        record.status = SageSyncRecord.Status.SYNCED
        record.sync_method = SageSyncRecord.SyncMethod.API
        record.external_reference = reference.strip()
        record.synced_at = timezone.now()
        record.last_error = ""
        record.last_message = "Synced to SAGE."

    record.attempts += 1
    record.last_attempt_at = attempted_at
    record.save()
    record_audit(
        action=AuditLog.Action.UPDATE, module="stores", request=request, instance=record,
        details="Attempted SAGE GRN sync.",
        changes={"status": record.status, "attempts": record.attempts},
        status="success" if record.status == SageSyncRecord.Status.SYNCED else "failure",
    )
    return record


@transaction.atomic
def mark_grn_synced(record_id, *, external_reference, note, request):
    record = SageSyncRecord.objects.select_for_update().get(pk=record_id)
    if record.status not in RETRYABLE_STATUSES:
        raise SageStatusConflict("Only pending or failed records can be marked synced.")
    record.status = SageSyncRecord.Status.SYNCED
    record.sync_method = SageSyncRecord.SyncMethod.MANUAL
    record.external_reference = external_reference
    record.synced_by = request.user
    record.synced_at = timezone.now()
    record.last_message = note or "Marked synced manually."
    record.last_error = ""
    record.save()
    record_audit(
        action=AuditLog.Action.UPDATE, module="stores", request=request, instance=record,
        details="Marked SAGE GRN synced manually.",
        changes={"external_reference": external_reference, "note": note, "status": record.status},
    )
    return record
