import re

from catalogue.models import CatalogueItem
from core.permissions import CanAccessFinance
from core.sage_300 import read_collection
from requisitions.models import PurchaseOrder
from stores.models import GoodsReceipt


DATASETS = {
    "items": ("Items", "IC/ICItems", ("ItemNumber", "Description", "StockingUnitOfMeasure", "Status")),
    "accounts": ("GL accounts", "GL/GLAccounts", (
        "AccountNumber", "Description", "StructureCode",
        *(f"AccountSegmentCode{number}" for number in range(1, 11)),
    )),
    "segment-codes": ("GL segment codes", "GL/GLSegmentCodes", (
        "SegmentNumber", "SegmentCodeKey", "SegmentCodeDescription",
    )),
    "purchase-orders": ("Purchase orders", "PO/POPurchaseOrders", ("PurchaseOrderNumber", "Vendor")),
    "receipts": ("Goods receipts", "PO/POGetReceipts", ("ReceiptNumber", "PurchaseOrderNumber", "Vendor")),
    "invoices": ("Invoices and payments", "AP/APPostedDocuments", (
        "DocumentNumber", "VendorNumber", "DocumentDate", "DueDate",
        "DocumentType", "CurrencyCode", "VendorCurrencyInvoiceAmount", "VendorCurrencyAmountDue",
        "FunctionalCurrencyInvoiceAmount", "FunctionalCurrencyAmountDue",
        "FullyPaid", "PaymentStatus", "DatePaymentStatusChanged", "DatePaid",
    )),
}
PREVIEW_LIMIT = 5


def greenhill_references(dataset, rows):
    if dataset == "items":
        codes = [row["ItemNumber"] for row in rows if isinstance(row.get("ItemNumber"), str)]
        return set(CatalogueItem.objects.filter(code__in=codes).exclude(code="").values_list("code", flat=True))
    if dataset == "receipts":
        numbers = [row["ReceiptNumber"] for row in rows if isinstance(row.get("ReceiptNumber"), str)]
        return set(GoodsReceipt.objects.filter(number__in=numbers).values_list("number", flat=True))
    if dataset == "purchase-orders":
        numbers = [row.get("PurchaseOrderNumber") for row in rows]
        ids = [
            int(number[3:])
            for number in numbers
            if isinstance(number, str) and re.fullmatch(r"PO-[0-9]{6,19}", number)
            and int(number[3:]) <= 2**63 - 1
        ]
        return {order.reference for order in PurchaseOrder.objects.filter(pk__in=ids).only("pk")}
    return set()


def preview_dataset(dataset, request, view):
    _, resource, allowed_fields = DATASETS[dataset]
    rows = list(read_collection(resource, limit=PREVIEW_LIMIT))
    field_names = {field for row in rows for field in row}
    fields = [field for field in allowed_fields if field in field_names]
    show_values = dataset != "invoices" or CanAccessFinance().has_permission(request, view)
    references = greenhill_references(dataset, rows)
    return {
        "sample_count": len(rows),
        "finance_values_restricted": not show_values,
        "fields": fields,
        "rows": [
            {
                "values": {
                    field: row[field] for field in fields
                    if field in row and isinstance(row[field], (str, int, float, bool))
                },
                "matching_reference": row.get(allowed_fields[0]) in references
                if isinstance(row.get(allowed_fields[0]), str) else False,
            }
            for row in rows
        ] if show_values else [],
    }
