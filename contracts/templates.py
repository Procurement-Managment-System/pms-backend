"""GreenHill contract templates (UAT 22 Dec, section 8).

Procurement uploads GreenHill's own Word contract with placeholders such as
``{{supplier_name}}``. Exporting a contract fills them from the contract, so
Procurement can review and edit the document in Word, then upload the signed
copy before dispatch. Without an uploaded template the bundled Holdings template is used.
"""
import re
from io import BytesIO
from decimal import Decimal
from zipfile import BadZipFile, ZipFile

from core.word_templates import TEMPLATES, fill_template

from configuration.services import organisation_today

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MAX_TEMPLATE_BYTES = 10 * 1024 * 1024

PLACEHOLDERS = {
    "contract_reference": "Contract reference, e.g. CT-2026-00012",
    "contract_title": "Contract title",
    "date": "Today's date",
    "supplier_name": "Supplier name",
    "supplier_address": "Supplier address",
    "supplier_email": "Supplier email",
    "supplier_contact": "Supplier contact person",
    "value": "Contract value, e.g. 180,000",
    "currency": "Currency (UGX)",
    "start_date": "Start date",
    "end_date": "End date",
    "notice_days": "Notice period in days",
    "description": "Scope of work",
    "obligations": "Obligations",
    "service_lines": "The awarded services, one per line",
    "school": "School or shop",
    "department": "Department",
    "requisition_reference": "Request reference, e.g. REQ-0008",
    "award_reference": "Award reference",
}


def _date(value):
    return value.strftime("%d %B %Y") if value else ""


def contract_values(contract):
    supplier = contract.supplier
    requisition = contract.requisition
    place = ""
    if requisition is not None:
        place = (requisition.shop.name if requisition.shop_id else
                 requisition.school.name if requisition.school_id else "")
    lines = []
    for line in contract.service_lines or []:
        price = f" at UGX {float(line['unit_price']):,.0f}" if line.get("unit_price") else ""
        lines.append(f"{line.get('name', 'Service')} × {line.get('quantity', '')}{price}")
    return {
        "contract_reference": contract.reference if contract.pk else f"Draft / REQ-{requisition.pk:04d}",
        "contract_title": contract.title,
        "date": _date(organisation_today()),
        "supplier_name": supplier.name,
        "supplier_address": ", ".join(filter(None, [getattr(supplier, "address", ""), getattr(supplier, "city", ""),
                                                    getattr(supplier, "country", "")])),
        "supplier_email": supplier.email or "",
        "supplier_contact": getattr(supplier, "contact_person", "") or "",
        "value": f"{contract.value:,.0f}",
        "currency": contract.currency,
        "start_date": _date(contract.start_date),
        "end_date": _date(contract.end_date),
        "notice_days": str(contract.notice_days),
        "description": contract.description,
        "obligations": contract.obligations,
        "service_lines": "\n".join(lines),
        "school": place,
        "department": contract.department.name if contract.department_id else "",
        "requisition_reference": f"REQ-{requisition.pk:04d}" if requisition is not None else "",
        "award_reference": contract.award.reference if getattr(contract, "award_id", None) else "",
    }


def validate_template(data):
    """A Word (.docx) file with a document body; returns the placeholders it uses."""
    if len(data) > MAX_TEMPLATE_BYTES:
        raise ValueError("The template is larger than 10 MB.")
    try:
        with ZipFile(BytesIO(data)) as archive:
            body = archive.read("word/document.xml").decode("utf-8")
    except (BadZipFile, KeyError, UnicodeDecodeError):
        raise ValueError("Upload a Word document (.docx).")
    text = re.sub(r"<[^>]+>", "", body)
    return sorted(set(re.findall(r"\{\{\s*([a-z_]+)\s*\}\}", text)) & set(PLACEHOLDERS))


def export_contract(contract):
    from .models import ContractTemplate
    values = contract_values(contract)
    template = ContractTemplate.objects.filter(is_active=True).order_by("-uploaded_at", "-pk").first()
    if template:
        with template.file.open("rb") as handle:
            data = handle.read()
    else:
        data = (TEMPLATES / "Contract.docx").read_bytes()

    # Unrecorded legal clauses and signatures are left for the parties to complete.
    values.update(
        goods_or_services=contract.get_kind_display(),
        greenhill_legal_entity_name="Greenhill Holdings",
        supplier_legal_name=values["supplier_name"],
        supplier_address_and_representative=", ".join(filter(None, [
            values["supplier_address"], values["supplier_contact"]])),
        agreed_scope_of_goods_or_services="\n".join(
            line.get("name", "") for line in contract.service_lines or []
        ) or contract.description,
        contract_value_and_currency=f"{contract.currency} {contract.value:,.2f}",
        party_obligations_and_performance_clause=contract.obligations,
        agreed_payment_terms=getattr(contract.winning_quote, "payment_terms", ""),
        delivery_or_service_location=(
            contract.description.partition(":")[2].strip()
            if contract.description.startswith(("Delivery or service location:", "Service location:"))
            else values["school"]
        ),
        milestones_and_acceptance_requirements="\n".join(
            f"{m.title} ({_date(m.due_date)}) {m.obligation}".strip()
            for m in contract.milestones.order_by("due_date", "pk")
        ) if contract.pk else "",
    )
    rows = []
    for line in contract.service_lines or [{}]:
        rate, qty = line.get("unit_price"), line.get("quantity")
        rows.append({
            "item_or_deliverable": line.get("name") or contract.title,
            "unit": line.get("unit") or "", "qty": qty or "",
            "unit_rate": f"{Decimal(rate):,.2f}" if rate else "",
            "line_amount": f"{Decimal(rate) * Decimal(str(qty)):,.2f}" if rate and qty else "",
        })
    return fill_template(data, values, rows=rows, marker="{{item_or_deliverable}}"), template
