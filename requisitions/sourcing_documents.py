"""Generate supplier-safe sourcing documents from authoritative saved requests."""
from io import BytesIO
from textwrap import wrap
from xml.sax.saxutils import escape
from zipfile import ZipFile, ZIP_DEFLATED

from configuration.services import format_kampala_datetime
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
from rest_framework.exceptions import ValidationError


def document_data(solicitation):
    if solicitation.status == "PUBLISHED" and solicitation.requirements:
        return solicitation.requirements
    if solicitation.prepared_quotation_id:
        return prepared_document_data(solicitation)
    from .sourcing import solicitation_requests
    requests = solicitation_requests(solicitation)
    lots = []
    for index, request in enumerate(requests, 1):
        lots.append({"number": index, "requisition_id": request.pk,
            "reference": f"REQ-{request.pk:04d}", "title": request.title,
            "department": request.department.name if request.department_id else "",
            "specifications": request.technical_specifications or "",
            "scope": request.title,
            "items": [{"name": item.catalogue_item.name if item.catalogue_item_id else item.custom_name,
                       "details": item.catalogue_item.description if item.catalogue_item_id else item.custom_details,
                       "quantity": item.quantity, "unit": item.unit or ""} for item in request.items.all()],
            "attachments": [{"id": a.pk, "name": a.original_name} for a in request.attachments.all()
                            if a.pk in solicitation.shared_attachment_ids]})
    return {"reference": solicitation.reference, "title": solicitation.title or solicitation.requisition.title,
            "kind": solicitation.get_kind_display(), "instructions": solicitation.instructions,
            "closing_at": solicitation.closing_at.isoformat(),
            "opening_at": solicitation.opening_at.isoformat() if solicitation.opening_at else None,
            "lots": lots}


def prepared_document_data(solicitation):
    """Render only the items saved in the supplier-facing quotation."""
    quotation = solicitation.prepared_quotation
    content = quotation.content
    grouped = {}
    for item in content.get("items", []):
        request_id = item["requisition_id"]
        if request_id not in grouped:
            grouped[request_id] = {
                "number": len(grouped) + 1,
                "requisition_id": request_id,
                "reference": item.get("reference", ""),
                "title": quotation.title,
                "department": item.get("department", ""),
                "scope": "",
                "specifications": "",
                "items": [],
                "attachments": [],
            }
        grouped[request_id]["items"].append({
            "name": item.get("name", ""),
            "details": item.get("details", ""),
            "quantity": item.get("quantity"),
            "unit": item.get("unit", ""),
        })
    return {
        "reference": quotation.reference,
        "title": quotation.title,
        "kind": "Request for proposal" if content.get("kind") == "RFP" else "Request for quotation",
        "instructions": content.get("instructions", ""),
        "closing_at": solicitation.closing_at.isoformat(),
        "opening_at": solicitation.opening_at.isoformat() if solicitation.opening_at else None,
        "lots": list(grouped.values()),
    }


def paragraphs(solicitation):
    data = document_data(solicitation)
    lines = [("GreenHill Procurement", "brand"), (data["kind"].upper(), "heading"),
             (data["title"], "title"), (f'Reference: {data["reference"]}', "normal"),
             (f'Closing: {format_kampala_datetime(data["closing_at"])}', "normal")]
    if data.get("opening_at"):
        lines.append((f'Opening: {format_kampala_datetime(data["opening_at"])}', "normal"))
    if solicitation.status != "PUBLISHED":
        lines.append(("DRAFT - NOT ISSUED", "heading"))
    lines.extend([("Instructions and terms", "heading"), (data["instructions"], "normal")])
    for lot in data["lots"]:
        lines.extend([(f'Lot {lot["number"]}: {lot["title"]}', "heading"),
                      (f'{lot["reference"]} | {lot["department"]}', "normal")])
        if lot["scope"]:
            lines.append((lot["scope"], "normal"))
        for index, item in enumerate(lot["items"], 1):
            lines.append((f'{index}. {item["name"]} | Quantity: {item["quantity"]} {item["unit"]}', "item"))
            lines.append(("Supplier unit price: ____________________    Line total: ____________________", "normal"))
            if item.get("details"):
                lines.append((item["details"], "normal"))
        if lot["specifications"]:
            lines.extend([("Technical specifications", "heading"), (lot["specifications"], "normal")])
        for attachment in lot["attachments"]:
            lines.append((f'Shared attachment: {attachment["name"]}', "normal"))
    lines.extend([("Supplier name: ____________________    Currency: ____________________", "normal"),
                  ("Total quotation amount: ____________________    Delivery / completion period: ____________________", "normal"),
                  ("Submit your response using the private invitation link before the stated closing time.", "normal")])
    return lines


def generate_document(solicitation, format="pdf"):
    if solicitation.prepared_quotation_id:
        from .quotation_templates import generate_quotation_file
        return generate_quotation_file(solicitation.prepared_quotation, format)
    lines = paragraphs(solicitation)
    output = BytesIO()
    if format == "docx":
        paragraphs_xml = []
        for text, style in lines:
            bold = "<w:b/>" if style != "normal" else ""
            size = "30" if style in {"brand", "title"} else "22"
            color = "7047EB" if style == "heading" else "172B46"
            for part in text.splitlines() or [""]:
                paragraphs_xml.append(f'<w:p><w:pPr><w:spacing w:after="120"/></w:pPr><w:r><w:rPr>{bold}<w:sz w:val="{size}"/><w:color w:val="{color}"/></w:rPr><w:t xml:space="preserve">{escape(part)}</w:t></w:r></w:p>')
        with ZipFile(output, "w", ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
            archive.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
            archive.writestr("word/document.xml", '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' + ''.join(paragraphs_xml) + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1000" w:right="1000" w:bottom="1000" w:left="1000"/></w:sectPr></w:body></w:document>')
        return output.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if format != "pdf":
        raise ValidationError({"format": "Choose pdf or docx."})
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica"), NameObject("/Encoding"): NameObject("/WinAnsiEncoding")}))
    bold = writer._add_object(DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica-Bold"), NameObject("/Encoding"): NameObject("/WinAnsiEncoding")}))
    commands, y, page_number = [], 792, 1
    def literal(value):
        return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    def finish():
        page = writer.add_blank_page(width=595, height=842)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font, NameObject("/F2"): bold})})
        commands.append(f"BT /F1 9 Tf .35 .4 .48 rg 48 30 Td (GreenHill Procurement | {solicitation.reference} | Page {page_number}) Tj ET")
        stream = DecodedStreamObject(); stream.set_data("\n".join(commands).encode("cp1252", errors="replace"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    for text, style in lines:
        size = 17 if style in {"brand", "title"} else 11 if style == "heading" else 10
        for part in text.splitlines() or [""]:
            for line in wrap(part, width=62 if size == 17 else 96, replace_whitespace=False) or [""]:
                if y < 60:
                    finish(); commands = []; y = 792; page_number += 1
                color = ".44 .28 .92" if style == "heading" else ".09 .17 .27"
                commands.append(f"BT /{'F2' if style != 'normal' else 'F1'} {size} Tf {color} rg 48 {y} Td ({literal(line)}) Tj ET")
                y -= size + 5
        y -= 6
    finish(); writer.write(output)
    return output.getvalue(), "application/pdf"
