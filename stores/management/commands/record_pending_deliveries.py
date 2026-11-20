from collections import Counter

from django.core.management.base import BaseCommand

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
            success, _, reason = record_delivery_for_received_po(
                order, receipt.verified_by, delivered_at=receipt.verified_at,
            )
            if success:
                recorded += 1
            else:
                reasons[reason] += 1

        self.stdout.write(f"Processed: {processed}, recorded: {recorded}, skipped: {sum(reasons.values())}")
        for reason, count in sorted(reasons.items()):
            self.stdout.write(f"  {count} × {reason}")
