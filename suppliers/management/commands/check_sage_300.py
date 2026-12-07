from django.core.management.base import BaseCommand, CommandError

from core.sage_300 import Sage300Error, read_collection


RESOURCES = {
    "suppliers": "AP/APVendors",
    "items": "IC/ICItems",
    "accounts": "GL/GLAccounts",
    "account-structures": "GL/GLAccountStructures",
    "purchase-orders": "PO/POPurchaseOrders",
    "receipts": "PO/POReceipts",
    "invoices": "AP/APPostedDocuments",
}


class Command(BaseCommand):
    help = "Check Sage 300 read access and show returned field names without record values."

    def add_arguments(self, parser):
        parser.add_argument("dataset", choices=RESOURCES)

    def handle(self, *args, **options):
        dataset = options["dataset"]
        try:
            rows = list(read_collection(RESOURCES[dataset], limit=1))
        except Sage300Error as exc:
            raise CommandError(str(exc)) from exc
        if not rows:
            self.stdout.write(f"{dataset}: connection succeeded. Sage returned no records.")
            return
        self.stdout.write(f"{dataset}: read succeeded. Fields: {', '.join(sorted(rows[0]))}")
