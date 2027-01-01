"""Read uploaded agreements and suggest reviewable register fields without saving records."""

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from pypdf import PdfReader
from pypdf.errors import PdfReadError
from rest_framework.exceptions import ValidationError

from departments.models import Department
from suppliers.models import Supplier


def read_contract(upload):
    if not upload or not upload.size:
        raise ValidationError({"file": "Choose a contract document."})
    if upload.size > 10 * 1024 * 1024:
        raise ValidationError({"file": "Use a document smaller than 10 MB."})
    extension = Path(upload.name).suffix.lower()
    try:
        upload.seek(0)
        if extension == ".pdf":
            reader = PdfReader(upload)
            if reader.is_encrypted or len(reader.pages) > 100:
                raise ValidationError(
                    {"file": "Use an unencrypted PDF with at most 100 pages."}
                )
            parts = []
            size = 0
            for page in reader.pages:
                part = page.extract_text() or ""
                size += len(part)
                if size > 500_000:
                    raise ValidationError(
                        {
                            "file": "The document contains too much text. Split it into smaller files."
                        }
                    )
                parts.append(part)
            text = "\n".join(parts)
        elif extension == ".docx":
            with ZipFile(upload) as archive:
                if (
                    sum(item.file_size for item in archive.infolist())
                    > 40 * 1024 * 1024
                ):
                    raise ValidationError(
                        {"file": "The Word document is too large when unpacked."}
                    )
                root = ElementTree.fromstring(archive.read("word/document.xml"))
                ns = {
                    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                }
                text = "\n".join(
                    "".join(node.itertext()) for node in root.findall(".//w:p", ns)
                )
        elif extension == ".txt":
            text = upload.read().decode("utf-8-sig")
        else:
            raise ValidationError(
                {"file": "Upload a PDF, Word (.docx) or UTF-8 text (.txt) agreement."}
            )
    except (
        PdfReadError,
        BadZipFile,
        ElementTree.ParseError,
        KeyError,
        UnicodeError,
        ValueError,
        OSError,
    ) as exc:
        raise ValidationError(
            {
                "file": "This document could not be read. Upload a valid PDF, Word (.docx) or UTF-8 text file."
            }
        ) from exc
    finally:
        upload.seek(0)
    if len(text) > 500_000:
        raise ValidationError(
            {
                "file": "The document contains too much text. Split it into smaller files."
            }
        )
    text = text.replace("\x00", "").strip()
    if not text:
        raise ValidationError(
            {
                "file": "No readable text was found. Scanned PDFs and photos need OCR; upload a text-based PDF or Word file, or fill in the details manually."
            }
        )
    return text


def labelled(text, labels):
    pattern = "|".join(re.escape(label) for label in labels)
    match = re.search(
        rf"^[ \t]*(?:{pattern})[ \t]*(?::|[–-])[ \t]*([^\n]+)", text, re.I | re.M
    )
    if not match:
        # Word tables often put the label and its value in successive paragraphs.
        match = re.search(
            rf"^[ \t]*(?:{pattern})[ \t]*:?\s*\n[ \t]*([^\n]+)", text, re.I | re.M
        )
    return match.group(1).strip() if match else ""


def section(text, labels):
    value = labelled(text, labels)
    if not value:
        return ""
    # Keep paragraphs following a labelled scope/obligations section, stopping at another heading.
    start = text.find(value)
    tail = text[start:].splitlines()
    lines = [tail[0]]
    for line in tail[1:]:
        if re.match(r"^\s*[\w /&()-]{2,60}:\s*", line) or len("\n".join(lines)) > 4000:
            break
        if not line.strip():
            break
        lines.append(line.strip())
    return "\n".join(lines)[:4000]


def parse_date(value):
    value = (
        re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", value, flags=re.I).strip().rstrip(".,")
    )
    for pattern in (
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d.%m.%Y",
        "%d %B %Y",
        "%d %b %Y",
        "%B %d, %Y",
        "%b %d, %Y",
    ):
        try:
            return datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            continue
    return None


def match_record(model, name, text):
    def normalise(value):
        return re.sub(r"[^a-z0-9]", "", value.casefold())

    if name:
        matches = [
            row.pk
            for row in model.objects.only("id", "name")
            if normalise(row.name) == normalise(name)
        ]
    else:
        # A full, unique registered name must appear in the document; never invent a supplier.
        matches = [
            row.pk
            for row in model.objects.only("id", "name")
            if len(row.name) >= 4
            and re.search(r"(?<!\w)" + re.escape(row.name) + r"(?!\w)", text, re.I)
        ]
    return matches[0] if len(matches) == 1 else None


def extract_contract(upload):
    text = read_contract(upload)
    fields = {}
    warnings = [
        "Review every suggested detail against the original agreement before saving."
    ]
    title = labelled(text, ["contract title", "agreement title", "title"])
    if not title:
        title = next(
            (
                line.strip()
                for line in text.splitlines()[:15]
                if re.search(r"\b(contract|agreement)\b", line, re.I)
                and 5 < len(line.strip()) <= 200
                and ":" not in line
                and not re.match(
                    r"\s*(contract|agreement)\s+(no\b|number\b|reference\b|value\b|amount\b|date\b)",
                    line,
                    re.I,
                )
            ),
            "",
        )
    if title:
        fields["title"] = title[:200]
    for key, labels in {
        "start_date": [
            "start date",
            "effective date",
            "commencement date",
            "contract start date",
        ],
        "end_date": [
            "end date",
            "expiry date",
            "expiration date",
            "contract end date",
            "termination date",
        ],
    }.items():
        raw = labelled(text, labels)
        if raw:
            parsed = parse_date(raw)
            if parsed:
                fields[key] = parsed
            else:
                warnings.append(
                    f"Check the {key.replace('_', ' ')}; its date format was not recognised."
                )
    if (
        fields.get("start_date")
        and fields.get("end_date")
        and fields["end_date"] < fields["start_date"]
    ):
        fields.pop("end_date")
        warnings.append(
            "The detected end date preceded the start date. Enter the correct end date."
        )
    amount = labelled(
        text,
        [
            "contract value",
            "total contract value",
            "contract amount",
            "total value",
            "total amount",
            "contract price",
        ],
    )
    if not amount:
        amounts = re.findall(
            r"\b(?:UGX|USh|Uganda shillings)\s*([\d][\d, ]*(?:\.\d{1,2})?)", text, re.I
        )
        if len(set(amounts)) == 1:
            amount = amounts[0]
    if amount:
        if re.search(r"\b(USD|EUR|GBP|KES|US\s*dollars)\b|[$€£]", amount, re.I):
            warnings.append(
                "The agreement uses another currency. Confirm a UGX value before saving."
            )
        else:
            match = re.search(r"\d[\d, ]*(?:\.\d{1,2})?", amount)
            if match:
                try:
                    value = Decimal(re.sub(r"[, ]", "", match.group()))
                    if 0 < value < Decimal("10000000000000000"):
                        fields["value"] = str(value.quantize(Decimal("0.01")))
                except InvalidOperation:
                    pass
    for key, model, labels in [
        (
            "supplier",
            Supplier,
            ["supplier", "supplier name", "service provider", "contractor"],
        ),
        ("department", Department, ["department", "department name"]),
    ]:
        name = labelled(text, labels)
        identifier = match_record(model, name, text)
        if identifier:
            fields[key] = identifier
        else:
            warnings.append(
                f"Select the registered {key}" + (f" for '{name}'." if name else ".")
            )
    raw_kind = labelled(text, ["contract type", "agreement type", "type"]).upper()
    if raw_kind in {"GOODS", "SERVICES", "WORKS"}:
        fields["kind"] = raw_kind
    notice = labelled(
        text, ["renewal notice", "notice period", "renewal notice period"]
    )
    match = re.search(r"\b(\d{1,3})\s*days?\b", notice, re.I)
    if match and 1 <= int(match.group(1)) <= 365:
        fields["notice_days"] = int(match.group(1))
    for key, labels in [
        (
            "description",
            ["scope", "scope of work", "description", "scope and description"],
        ),
        (
            "obligations",
            ["supplier obligations", "obligations", "contractor obligations"],
        ),
    ]:
        content = section(text, labels)
        if content:
            fields[key] = content
    missing = [
        name
        for name in [
            "title",
            "supplier",
            "department",
            "value",
            "start_date",
            "end_date",
            "description",
        ]
        if name not in fields
    ]
    if missing:
        warnings.append(
            "Fill in details that could not be identified: "
            + ", ".join(name.replace("_", " ") for name in missing)
            + "."
        )
    return {
        "file_name": Path(upload.name).name,
        "fields": fields,
        "warnings": warnings,
        "text_preview": text[:8000],
    }



def service_contract_draft_data(requisition, data):
    """Fill commercial fields from the sourcing decision, leaving dates for procurement."""
    from requisitions.models import Requisition
    from requisitions.orders import awarded_line_prices, finalized_purchase_order_award, purchase_order_solicitation

    from requisitions.models import Award
    from requisitions.orders import chosen_document
    chosen = chosen_document(requisition)
    if chosen == Award.NextDocument.PURCHASE_ORDER:
        raise ValidationError({"requisition": "This award goes to a purchase order, not a contract."})
    whole = chosen == Award.NextDocument.CONTRACT
    if not whole and requisition.request_type not in (Requisition.RequestType.SERVICES, Requisition.RequestType.MIXED):
        raise ValidationError({"requisition": "Choose a contract when finalizing the goods award."})
    items = list(requisition.items.select_related("catalogue_item"))
    service_items = (
        [item for item in items if item.item_type == Requisition.RequestType.SERVICES]
        if requisition.request_type == Requisition.RequestType.MIXED and not whole else items
    )
    if not service_items or (not requisition.department_id and not requisition.fulfilment_group_id):
        raise ValidationError({"requisition": "Awarded lines and a department are required."})
    solicitation = purchase_order_solicitation(requisition)
    if solicitation:
        award = finalized_purchase_order_award(solicitation)
        if not award:
            raise ValidationError({"requisition": "Finalize the service award before generating the contract."})
        quote = award.winning_quote
        supplier_id = quote.invitation.supplier_id
        prices = awarded_line_prices(requisition, solicitation, quote, items)
        if all(item.pk in prices for item in service_items):
            value = sum(prices[item.pk] * item.quantity for item in service_items)
        elif (whole or requisition.request_type == Requisition.RequestType.SERVICES) and not solicitation.request_links.exclude(requisition=requisition).exists():
            value = quote.amount
        else:
            raise ValidationError({"requisition": "The winning quote must cover every awarded line."})
    else:
        decision = getattr(requisition, "single_source_purchase", None)
        if not decision or any(not item.estimated_unit_cost or item.estimated_unit_cost <= 0 for item in service_items):
            raise ValidationError({"requisition": "An approved single-source supplier and priced service lines are required."})
        supplier_id = decision.supplier_id
        value = sum(item.estimated_unit_cost * item.quantity for item in service_items)

    from requisitions.catalogue_workflow import validate_fulfilment
    validate_fulfilment(requisition, value, None if whole else 'services')
    return {
        "title": data.get("title", requisition.title),
        "description": data.get("description", requisition.title),
        "start_date": data.get("start_date"),
        "end_date": data.get("end_date"),
        "obligations": data.get("obligations", ""),
        "contract_officer": data.get("contract_officer") or None,
        "requisition": requisition.pk,
        "supplier": supplier_id,
        "department": requisition.department_id,
        "kind": "GOODS" if requisition.request_type == Requisition.RequestType.GOODS else "SERVICES",
        "value": value,
    }
