"""Validate and fill document files using saved commercial records, never client values."""

from io import BytesIO
from pathlib import Path
import re
from xml.dom import minidom
from zipfile import ZipFile, ZIP_DEFLATED

from pypdf import PdfReader, PdfWriter
from rest_framework.exceptions import ValidationError

FIELDS = {
    "reference": "Purchase-order reference",
    "issued_date": "Date the purchase order was created",
    "supplier_name": "Supplier name",
    "supplier_email": "Supplier email",
    "supplier_address": "Supplier address",
    "request_title": "Purchase request title",
    "department": "Department name",
    "total": "Order total",
    "currency": "Order currency (UGX)",
    "delivery_address": "Delivery address",
    "expected_delivery_date": "Expected delivery date",
    "terms": "Saved purchase-order terms",
    "items": "All saved item quantities, prices and totals",
    "delivered_date": "Recorded delivery date (receipts only)",
    "received_by": "Person who recorded delivery (receipts only)",
    "receipt_notes": "Recorded delivery notes (receipts only)",
    "verification": "Delivery verification status (receipts only)",
}
RECEIPT_FIELDS = {"delivered_date", "received_by", "receipt_notes", "verification"}
TOKEN = re.compile(r"{{\s*([^{}]+?)\s*}}")
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _text(node):
    return "".join(
        child.data for child in node.childNodes if child.nodeType == child.TEXT_NODE
    )


def _word_parts(data):
    archive = ZipFile(BytesIO(data))
    entries = archive.infolist()
    if (
        len(entries) > 2000
        or sum(item.file_size for item in entries) > 50 * 1024 * 1024
    ):
        raise ValueError("Word template is too large when expanded.")
    names = set(archive.namelist())
    if not {"[Content_Types].xml", "word/document.xml"}.issubset(names):
        raise ValueError("Upload a valid Word .docx file.")
    if any("vbaproject" in name.lower() or "activex" in name.lower() for name in names):
        raise ValueError("Templates cannot contain macros or ActiveX controls.")
    parts = {}
    for name in names:
        if name.startswith("word/") and name.endswith(".xml"):
            raw = archive.read(name)
            if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
                raise ValueError("Unsupported XML in Word template.")
            parts[name] = minidom.parseString(raw)
    return archive, parts


def inspect_template(upload, document_type):
    """Read without reserving any configuration record; return validated merge fields."""
    if upload.size > 10 * 1024 * 1024:
        raise ValidationError({"file": "Templates must be 10 MB or smaller."})
    extension = Path(upload.name).suffix.lower()
    data = upload.read()
    upload.seek(0)
    try:
        if extension == ".docx":
            archive, parts = _word_parts(data)
            with archive:
                fields = {
                    match.group(1).strip()
                    for root in parts.values()
                    for paragraph in root.getElementsByTagNameNS(W, "p")
                    for match in TOKEN.finditer(
                        "".join(
                            _text(node)
                            for node in paragraph.getElementsByTagNameNS(W, "t")
                        )
                    )
                }
        elif extension == ".pdf" and data.startswith(b"%PDF-"):
            reader = PdfReader(BytesIO(data), strict=True)
            if reader.is_encrypted or len(reader.pages) > 100:
                raise ValueError("Use an unencrypted PDF with no more than 100 pages.")
            form = reader.trailer["/Root"].get("/AcroForm", {})
            if hasattr(form, "get_object"):
                form = form.get_object()
            if "/XFA" in form or "/OpenAction" in reader.trailer["/Root"]:
                raise ValueError("Use a standard PDF form without automatic actions.")
            pdf_fields = reader.get_fields() or {}
            if any(field.get("/FT") != "/Tx" for field in pdf_fields.values()):
                raise ValueError("Use text form fields for automatic filling.")
            fields = set(pdf_fields)
            visible = set()
            for page in reader.pages:
                for annotation in page.get("/Annots", []):
                    widget = annotation.get_object()
                    parent = widget.get("/Parent", widget)
                    if hasattr(parent, "get_object"):
                        parent = parent.get_object()
                    if widget.get("/Subtype") == "/Widget":
                        visible.add(widget.get("/T", parent.get("/T")))
            if fields - visible:
                raise ValueError("Every PDF field must have a visible text box.")
            # Reject incomplete PDF font/form resources before accepting a file.
            writer = PdfWriter()
            writer.append(reader)
            for page in writer.pages:
                writer.update_page_form_field_values(
                    page, dict.fromkeys(fields, "Template field"), auto_regenerate=False
                )
        else:
            raise ValueError("Upload a Word .docx file or a fillable PDF.")
        allowed = (
            set(FIELDS) if document_type == "receipt" else set(FIELDS) - RECEIPT_FIELDS
        )
        if not fields:
            raise ValueError(
                "Add supported Word placeholders or PDF text fields before uploading."
            )
        if fields - allowed:
            raise ValueError(
                "Unsupported fields: " + ", ".join(sorted(fields - allowed))
            )
        return sorted(fields)
    except ValidationError:
        raise
    except Exception as error:
        # Parser errors are reported as a field error; no broken file is saved.
        raise ValidationError(
            {"file": str(error)[:400] or "The template could not be read."}
        ) from error


def fill_template(asset, values):
    with asset.file.open("rb") as handle:
        data = handle.read()
    output = BytesIO()
    if asset.original_name.lower().endswith(".pdf"):
        reader = PdfReader(BytesIO(data))
        writer = PdfWriter()
        writer.append(reader)
        for page in writer.pages:
            writer.update_page_form_field_values(
                page,
                {key: str(values[key]) for key in asset.fields},
                auto_regenerate=False,
                flatten=True,
            )
        writer.remove_annotations(subtypes="/Widget")
        writer.write(output)
        return output.getvalue(), "application/pdf", ".pdf"
    archive, parts = _word_parts(data)
    with archive, ZipFile(output, "w", ZIP_DEFLATED) as result:
        for entry in archive.infolist():
            if entry.filename not in parts:
                result.writestr(entry, archive.read(entry.filename))
                continue
            root = parts[entry.filename]
            for paragraph in root.getElementsByTagNameNS(W, "p"):
                nodes = list(paragraph.getElementsByTagNameNS(W, "t"))
                text = "".join(_text(node) for node in nodes)
                for match in reversed(list(TOKEN.finditer(text))):
                    offset = 0
                    for node in nodes:
                        original = _text(node)
                        end = offset + len(original)
                        if offset < match.end() and end > match.start():
                            left = max(0, match.start() - offset)
                            right = min(len(original), match.end() - offset)
                            replacement = (
                                str(values[match.group(1).strip()])
                                if offset <= match.start() < end
                                else ""
                            )
                            for child in list(node.childNodes):
                                node.removeChild(child)
                            # Real line breaks work in Word tables and paragraphs.
                            lines = (
                                original[:left] + replacement + original[right:]
                            ).split("\n")
                            node.appendChild(root.createTextNode(lines[0]))
                            cursor = node
                            for line in lines[1:]:
                                br = root.createElementNS(W, "w:br")
                                following = root.createElementNS(W, "w:t")
                                following.appendChild(root.createTextNode(line))
                                following.setAttribute("xml:space", "preserve")
                                cursor.parentNode.insertBefore(br, cursor.nextSibling)
                                cursor.parentNode.insertBefore(
                                    following, br.nextSibling
                                )
                                cursor = following
                            node.setAttribute("xml:space", "preserve")
                        offset = end
            result.writestr(entry, root.toxml(encoding="utf-8"))
    return (
        output.getvalue(),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    )


def order_values(order, delivery=None):
    values = dict.fromkeys(FIELDS, "")
    values.update(
        reference=order.reference,
        issued_date=order.generated_at.date().isoformat(),
        supplier_name=order.supplier_name,
        supplier_email=order.supplier_email,
        supplier_address=order.supplier_address,
        request_title=order.requisition_title,
        department=order.department_name,
        total=str(order.total),
        currency="UGX",
        delivery_address=order.delivery_address,
        expected_delivery_date=str(order.expected_delivery_date or ""),
        terms=order.terms,
        items="\n".join(
            f"{line['name']} | {line['quantity']} {line['unit']} | {line['unit_price']} UGX | {line['total']} UGX"
            for line in order.lines
        ),
    )
    if delivery:
        values.update(
            delivered_date=delivery.delivered_at.date().isoformat(),
            received_by=delivery.recorded_by.get_full_name()
            or delivery.recorded_by.get_username(),
            receipt_notes=delivery.notes,
            verification=delivery.get_verification_display(),
        )
    return values


def approved_order_document(order, document_type="purchase_order", delivery=None):
    """Select the newest effective approved file for this school, then the global file."""
    from .models import SystemSetting, DocumentTemplateFile
    from .services import organisation_today

    school = (
        order.requisition.department.campus if order.requisition.department_id else ""
    )
    matches = []
    for setting in SystemSetting.objects.filter(
        key__startswith="workspace.", is_secret=False
    ):
        content = setting.cast_value()
        if not isinstance(content, dict) or content.get("tab") != "Document templates":
            continue
        record = content.get("record", {})
        details = record.get("details", {})
        scope = record.get("scope", "All schools")
        if (
            record.get("status") != "Active"
            or details.get("document_type") != document_type
            or scope not in {"All schools", school}
        ):
            continue
        effective = details.get("effective_from", "")
        if effective and effective > organisation_today().isoformat():
            continue
        matches.append(
            (scope != "All schools", setting.updated_at, details.get("file_id"))
        )
    if not matches:
        return None
    asset = DocumentTemplateFile.objects.get(pk=max(matches)[2])
    return fill_template(asset, order_values(order, delivery))
