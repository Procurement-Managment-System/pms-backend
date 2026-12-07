from urllib.parse import quote, urljoin, urlsplit

import requests
from django.conf import settings
from django.core import signing
from django.db import IntegrityError, transaction
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import CanAccessProcurement, PROCUREMENT_ROLE_PATTERN

from .models import SageSupplierLink, Supplier


VENDOR_FIELDS = ("VendorNumber", "VendorName", "ShortName", "Status", "CurrencyCode", "TaxGroup")
MATCH_TOKEN_SALT = "sage-supplier-preview"


class SageVendorError(Exception):
    pass


def fetch_vendors():
    base_url = settings.SAGE_300_API_URL.rstrip("/")
    base = urlsplit(base_url)
    if base.scheme != "https" or not base.hostname or base.username or base.query or base.fragment:
        raise SageVendorError("Configure the Sage 300 HTTPS API URL.")
    company = quote(settings.SAGE_300_COMPANY, safe="")
    if not all((company, settings.SAGE_300_USERNAME, settings.SAGE_300_PASSWORD)):
        raise SageVendorError("Configure the Sage 300 company and test credentials.")

    endpoint = f"{base_url}/v1.0/-/{company}/AP/APVendors"
    expected_url = urlsplit(endpoint)
    next_url = endpoint
    params = {"$select": ",".join(VENDOR_FIELDS)}
    vendors = []
    visited = set()
    try:
        with requests.Session() as session:
            session.auth = (settings.SAGE_300_USERNAME, settings.SAGE_300_PASSWORD)
            while next_url:
                url = urlsplit(next_url)
                if url._replace(query="") != expected_url or next_url in visited:
                    raise SageVendorError("Sage returned an invalid vendor pagination link.")
                visited.add(next_url)
                response = session.get(next_url, params=params, timeout=(4, 15), allow_redirects=False)
                if response.status_code != 200:
                    raise SageVendorError(f"Sage vendor read returned HTTP {response.status_code}.")
                page = response.json()
                if not isinstance(page, dict) or not isinstance(page.get("value"), list):
                    raise SageVendorError("Sage returned an unexpected vendor response.")
                for vendor in page["value"]:
                    if not isinstance(vendor, dict) or not all(
                        isinstance(vendor.get(field), str) and vendor[field].strip()
                        for field in ("VendorNumber", "VendorName")
                    ) or len(vendor["VendorNumber"]) > 128:
                        raise SageVendorError("A Sage vendor is missing its code or name.")
                    vendors.append({field: vendor.get(field) for field in VENDOR_FIELDS})
                next_link = page.get("@odata.nextLink")
                if next_link and not isinstance(next_link, str):
                    raise SageVendorError("Sage returned an invalid vendor pagination link.")
                next_url = urljoin(next_url, next_link) if next_link else None
                params = None
    except (requests.RequestException, ValueError) as exc:
        raise SageVendorError("Could not read suppliers from Sage. Check the server connection.") from exc
    return vendors


class SageSupplierPreviewView(APIView):
    permission_classes = [CanAccessProcurement]

    def is_operator(self, user):
        return user.pk == settings.SAGE_SYNC_OPERATOR_ID and user.groups.filter(
            name__iregex=PROCUREMENT_ROLE_PATTERN
        ).exists()

    def get(self, request):
        return Response({"can_sync": self.is_operator(request.user)})

    def post(self, request):
        if not self.is_operator(request.user):
            self.permission_denied(request, message="Only the designated Procurement Officer can sync with Sage.")
        if "match_token" in request.data:
            return self.confirm_match(request)
        try:
            vendors = fetch_vendors()
        except SageVendorError as exc:
            return Response({"detail": str(exc)}, status=502)

        suppliers_by_name = {}
        for supplier_id, name in Supplier.objects.values_list("id", "name"):
            suppliers_by_name.setdefault(name.strip().casefold(), []).append(
                {"id": supplier_id, "name": name}
            )
        links = {
            link.vendor_number: link.supplier
            for link in SageSupplierLink.objects.filter(company=settings.SAGE_300_COMPANY).select_related("supplier")
        }
        preview = []
        for vendor in vendors:
            vendor_number = vendor["VendorNumber"]
            linked_supplier = links.get(vendor_number)
            matches = suppliers_by_name.get(vendor["VendorName"].strip().casefold(), [])
            match_token = None
            if not linked_supplier and len(matches) == 1:
                match_token = signing.dumps({
                    "operator": request.user.pk,
                    "company": settings.SAGE_300_COMPANY,
                    "vendor": vendor_number,
                    "supplier": matches[0]["id"],
                    "name": matches[0]["name"],
                }, salt=MATCH_TOKEN_SALT)
            preview.append({
                "vendor": vendor,
                "possible_matches": matches,
                "linked_supplier": linked_supplier.name if linked_supplier else None,
                "match_token": match_token,
            })
        return Response({"vendors": preview})

    def confirm_match(self, request):
        token = request.data["match_token"]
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
                    pk=match["supplier"], name=match["name"],
                ).first()
                if supplier is None:
                    return Response({"detail": "The supplier changed. Run the preview again."}, status=409)
                link, _ = SageSupplierLink.objects.get_or_create(
                    company=match["company"], vendor_number=match["vendor"],
                    defaults={"supplier": supplier},
                )
                if link.supplier_id == supplier.pk:
                    return Response({"linked_supplier": supplier.name})
        except IntegrityError:
            pass
        return Response({"detail": "The Sage vendor or GreenHill supplier already has a different link."}, status=409)
