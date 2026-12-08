"""Generate supplier-safe sourcing documents from authoritative saved requests."""
from types import SimpleNamespace

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from configuration.services import ORGANISATION_TIME_ZONE
from .quotation_templates import generate_quotation_file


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
    from .quotation_files import PROPOSAL_FIELDS

    proposal = {field: content[field] for field in PROPOSAL_FIELDS if field in content}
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
        **proposal,
    }


def proposal_details(document):
    from .quotation_files import PROPOSAL_FIELDS

    return {field: document[field] for field in PROPOSAL_FIELDS if field in document}


def quotation_for_solicitation(solicitation):
    data = document_data(solicitation)
    if solicitation.prepared_quotation_id:
        content = dict(solicitation.prepared_quotation.content)
    else:
        content = {
            "items": [
                {
                    **item,
                    "reference": lot["reference"],
                    "department": lot["department"],
                    "details": "\n".join(filter(None, (lot["title"], item["details"], lot["specifications"]))),
                }
                for lot in data["lots"] for item in lot["items"]
            ],
            "instructions": data["instructions"],
        }

    issued = solicitation.published_at or solicitation.created_at or timezone.now()
    content.update(
        kind=solicitation.kind,
        issued_on=timezone.localdate(issued, ORGANISATION_TIME_ZONE).isoformat(),
        sent=bool(solicitation.published_at),
        closing_at=data["closing_at"],
        opening_at=data.get("opening_at"),
    )
    return SimpleNamespace(reference=data["reference"], title=data["title"], content=content)


def generate_document(solicitation, format="pdf"):
    if format not in {"pdf", "docx", "xlsx"}:
        raise ValidationError({"file_format": "Choose PDF, Word or Excel."})
    if format == "pdf" and solicitation.published_pdf:
        return bytes(solicitation.published_pdf), "application/pdf"
    return generate_quotation_file(quotation_for_solicitation(solicitation), format)
