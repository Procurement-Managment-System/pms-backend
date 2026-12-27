from django.conf import settings
from django.core import signing
from django.db import IntegrityError, transaction
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import CanAccessProcurement, is_auditor
from shared_auth.grants import PROCUREMENT_OFFICER_PERMISSION, has_pms_permission
from core.sage_300 import Sage300Error, read_collection

from .models import SageSupplierLink, Supplier
from .sage_datasets import DATASETS, preview_dataset


VENDOR_FIELDS = ("VendorNumber", "VendorName", "ShortName", "Status", "CurrencyCode", "TaxGroup")
MATCH_TOKEN_SALT = "sage-supplier-preview"


def fetch_vendors():
    vendors = []
    vendor_numbers = set()
    for vendor in read_collection("AP/APVendors", fields=VENDOR_FIELDS):
        if not all(
            isinstance(vendor.get(field), str) and vendor[field].strip()
            for field in ("VendorNumber", "VendorName")
        ) or len(vendor["VendorNumber"]) > 128:
            raise Sage300Error("A Sage vendor has an invalid code or name.")
        vendor_number = vendor["VendorNumber"]
        if vendor_number in vendor_numbers:
            raise Sage300Error("Sage returned a duplicate vendor code. Run the preview again.")
        vendor_numbers.add(vendor_number)
        vendors.append({field: vendor.get(field) for field in VENDOR_FIELDS})
    return vendors


class SageSupplierPreviewView(APIView):
    permission_classes = [CanAccessProcurement]

    def is_operator(self, user):
        return not is_auditor(user) and has_pms_permission(user, PROCUREMENT_OFFICER_PERMISSION)

    def get(self, request):
        can_sync = self.is_operator(request.user)
        return Response({
            "can_sync": can_sync,
            "datasets": [{"id": key, "label": value[0]} for key, value in DATASETS.items()] if can_sync else [],
        })

    def post(self, request):
        if not self.is_operator(request.user):
            self.permission_denied(request, message="Only Procurement Officers can sync with Sage.")
        if "match_token" in request.data:
            return self.confirm_match(request)
        try:
            if "dataset" in request.data:
                dataset = request.data["dataset"]
                if not isinstance(dataset, str) or dataset not in DATASETS:
                    return Response({"detail": "Choose a supported Sage dataset."}, status=400)
                return Response(preview_dataset(dataset, request, self))
            vendors = fetch_vendors()
        except Sage300Error as exc:
            return Response({"detail": str(exc)}, status=502)

        suppliers_by_name = {}
        links = {
            link.vendor_number: link.supplier
            for link in SageSupplierLink.objects.filter(company=settings.SAGE_300_COMPANY).select_related("supplier")
        }
        linked_ids = {supplier.pk for supplier in links.values()}
        available_suppliers = []
        for supplier_id, name in Supplier.objects.values_list("id", "name"):
            if supplier_id not in linked_ids:
                supplier = {"id": supplier_id, "name": name}
                available_suppliers.append(supplier)
                suppliers_by_name.setdefault(name.strip().casefold(), []).append(supplier)
        preview = []
        for vendor in vendors:
            vendor_number = vendor["VendorNumber"]
            linked_supplier = links.get(vendor_number)
            matches = suppliers_by_name.get(vendor["VendorName"].strip().casefold(), [])
            match_token = None
            if not linked_supplier:
                match_token = signing.dumps({
                    "operator": request.user.pk,
                    "company": settings.SAGE_300_COMPANY,
                    "vendor": vendor_number,
                }, salt=MATCH_TOKEN_SALT)
            preview.append({
                "vendor": vendor,
                "possible_matches": matches,
                "linked_supplier": linked_supplier.name if linked_supplier else None,
                "match_token": match_token,
            })
        return Response({"vendors": preview, "available_suppliers": available_suppliers})

    def confirm_match(self, request):
        token = request.data["match_token"]
        supplier_id = request.data.get("supplier_id")
        if type(supplier_id) is not int or not 0 < supplier_id <= 2**63 - 1:
            return Response({"detail": "Select an existing GreenHill supplier."}, status=400)
        try:
            if not isinstance(token, str):
                raise signing.BadSignature()
            match = signing.loads(token, salt=MATCH_TOKEN_SALT, max_age=1800)
        except signing.BadSignature:
            return Response({"detail": "Run the supplier preview again before confirming this match."}, status=400)
        if match["operator"] != request.user.pk or match["company"] != settings.SAGE_300_COMPANY:
            return Response({"detail": "This match belongs to a different operator or Sage company."}, status=403)

        try:
            with transaction.atomic():
                supplier = Supplier.objects.select_for_update().filter(
                    pk=supplier_id,
                ).first()
                if supplier is None:
                    return Response({"detail": "The supplier changed. Run the preview again."}, status=409)
                link, created = SageSupplierLink.objects.get_or_create(
                    company=match["company"], vendor_number=match["vendor"],
                    defaults={"supplier": supplier},
                )
                if link.supplier_id == supplier.pk:
                    if created:
                        record_audit(
                            action=AuditLog.Action.UPDATE,
                            module="suppliers",
                            request=request,
                            instance=supplier,
                            details="Linked supplier to a Sage vendor.",
                            changes={"sage_company": link.company, "sage_vendor_number": link.vendor_number},
                        )
                    return Response({"linked_supplier": supplier.name})
        except IntegrityError:
            pass
        return Response({"detail": "The Sage vendor or GreenHill supplier already has a different link."}, status=409)
