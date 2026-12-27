"""GreenHill contract templates (UAT 22 Dec, section 8).

Procurement uploads GreenHill's own Word contract with placeholders such as
``{{supplier_name}}``. Exporting a contract fills them from the contract, so
Procurement can review and edit the document in Word, then upload the signed
copy before dispatch. Without an uploaded template a plain GreenHill
contract is generated.
"""
import re
from io import BytesIO
from xml.sax.saxutils import escape
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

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
        "contract_reference": contract.reference,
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


def _placeholder_pattern(name):
    """Matches {{name}} even when Word splits it across formatting runs."""
    gap = r"(?:<[^>]+>)*"
    chars = gap.join(re.escape(char) for char in "{{") + gap + r"\s*" + gap
    chars += gap.join(re.escape(char) for char in name) + gap + r"\s*" + gap
    chars += gap.join(re.escape(char) for char in "}}")
    return re.compile(chars)


def _xml_text(value):
    """Escaped text; new lines become Word line breaks inside the same run."""
    return '</w:t><w:br/><w:t xml:space="preserve">'.join(escape(part) for part in str(value).split("\n"))


def fill_template(data, values):
    source = ZipFile(BytesIO(data))
    output = BytesIO()
    with source, ZipFile(output, "w", ZIP_DEFLATED) as target:
        for item in source.infolist():
            content = source.read(item.filename)
            if re.match(r"word/(document|header\d*|footer\d*)\.xml$", item.filename):
                xml = content.decode("utf-8")
                for name, value in values.items():
                    xml = _placeholder_pattern(name).sub(lambda _match, v=value: _xml_text(v), xml)
                content = xml.encode("utf-8")
            target.writestr(item, content)
    return output.getvalue()


def _paragraph(text, bold=False, size=22):
    runs = '<w:br/>'.join(
        f'<w:r><w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial"/>{"<w:b/>" if bold else ""}<w:sz w:val="{size}"/></w:rPr>'
        f'<w:t xml:space="preserve">{escape(line)}</w:t></w:r>' for line in str(text).split("\n"))
    return f'<w:p><w:pPr><w:spacing w:before="80" w:after="80"/></w:pPr>{runs}</w:p>'


def default_contract(values):
    """A plain GreenHill service contract, used until a template is uploaded."""
    v = values
    parts = [
        _paragraph("GREENHILL SCHOOLS", True, 32),
        _paragraph("SERVICE CONTRACT", True, 28),
        _paragraph(f"Reference: {v['contract_reference']}     Date: {v['date']}"),
        _paragraph(f"{v['contract_title']}", True),
        _paragraph("Between", True),
        _paragraph(f"Greenhill Schools{(' (' + v['school'] + ')') if v['school'] else ''}, the Client, and"),
        _paragraph(f"{v['supplier_name']}{(', ' + v['supplier_address']) if v['supplier_address'] else ''}, the Service Provider."),
        _paragraph("1. Scope of work", True), _paragraph(v["description"] or "—"),
        _paragraph("2. Services", True), _paragraph(v["service_lines"] or "As described in the scope of work."),
        _paragraph("3. Contract price", True),
        _paragraph(f"{v['currency']} {v['value']}, as awarded ({v['award_reference'] or 'direct procurement'}) for {v['requisition_reference']}."),
        _paragraph("4. Duration", True),
        _paragraph(f"From {v['start_date']} to {v['end_date']}. Either party gives {v['notice_days']} days' written notice to end the contract."),
        _paragraph("5. Obligations", True), _paragraph(v["obligations"] or "—"),
        _paragraph("6. Payment", True),
        _paragraph("Payment follows Greenhill's verification of the services delivered and a valid invoice."),
        _paragraph("Signed for Greenhill Schools: ______________________   Date: ____________", True),
        _paragraph(f"Signed for {v['supplier_name']}: ______________________   Date: ____________", True),
    ]
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        archive.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        archive.writestr("word/document.xml", '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' + "".join(parts) + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1000" w:right="1000" w:bottom="1000" w:left="1000"/></w:sectPr></w:body></w:document>')
    return output.getvalue()


def export_contract(contract):
    from .models import ContractTemplate
    values = contract_values(contract)
    template = ContractTemplate.objects.filter(is_active=True).order_by("-uploaded_at", "-pk").first()
    if template:
        with template.file.open("rb") as handle:
            return fill_template(handle.read(), values), template
    return default_contract(values), None
