from collections import Counter

from django.core.management.base import BaseCommand
from django.db import transaction

from audit.models import AuditLog
from audit.services import record_audit

from requisitions.models import PurchaseOrder
from stores.models import GoodsReceipt
from stores.services import record_delivery_for_received_po


class Command(BaseCommand):
    help = "Record requester deliveries for fully received purchase orders."

    def handle(self, *args, **options):
        orders = PurchaseOrder.objects.filter(
            receiving_status=PurchaseOrder.ReceivingStatus.RECEIVED,
            requisition__delivery__isnull=True,
        ).order_by("pk")
        processed = recorded = 0
        reasons = Counter()
        for order in orders.iterator():
            processed += 1
            receipt = order.goods_receipts.filter(
                status=GoodsReceipt.Status.VERIFIED,
            ).order_by("-verified_at", "-pk").first()
            if not receipt or not receipt.verified_by_id:
                reasons["The final verified receipt has no recorded verifier."] += 1
                continue
            with transaction.atomic():
                success, transitioned, reason = record_delivery_for_received_po(
                    order, receipt.verified_by, delivered_at=receipt.verified_at,
                )
                if success:
                    record_audit(
                        action=AuditLog.Action.UPDATE, module="stores", instance=order,
                        details="Recorded pending requisition delivery.",
                        changes={
                            "delivery_recorded": success, "requisition_transitioned": transitioned,
                            "delivery_reason": reason, "receipt_verifier_id": receipt.verified_by_id,
                        },
                    )
            if success:
                recorded += 1
            else:
                reasons[reason] += 1

        self.stdout.write(f"Processed: {processed}, recorded: {recorded}, skipped: {sum(reasons.values())}")
        for reason, count in sorted(reasons.items()):
            self.stdout.write(f"  {count} × {reason}")
