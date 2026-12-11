"""Discover, move, and restore private documents whose owners are complete."""

from dataclasses import dataclass
from django.contrib.contenttypes.models import ContentType
from django.core.files.storage import FileSystemStorage
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from core.private_storage import archive_storage
from .archive_documents import copy_verified, fingerprint
from .models import ArchivedDocument, RetentionPolicy
from .services import active_retention_policy, evaluate_record_retention, organisation_today


@dataclass
class Candidate:
    obj: object
    field_name: str
    record_type: str
    title: str
    owner: str
    last_activity: object
    blocked: list[str]


def _candidates():
    from audit.models import AuditEvidence, AuditException, AuditFinding, AuditIssueReply
    from catalogue.models import CatalogueSubmission
    from configuration.models import BudgetSubmission, DocumentTemplateFile
    from contracts.models import Contract, ContractDocument, ServiceEvidence
    from invoices.models import SupplierInvoice
    from requisitions.models import (
        RequisitionAttachment, RequisitionPayment,
        SupplierQuoteAttachment,
    )
    from stores.models import DeliveryDiscrepancy, DiscrepancyPhoto
    from suppliers.models import Supplier, SupplierDocument

    for obj in RequisitionAttachment.objects.select_related("requisition"):
        req = obj.requisition
        blocked = _requisition_document_blockers(req)
        if obj.verification_status == obj.VerificationStatus.PENDING:
            blocked.append("attachment verification is pending")
        yield Candidate(obj, "file", RetentionPolicy.RecordType.REQUISITION,
                        obj.original_name, req.title, req.updated_at, blocked)
    for obj in RequisitionPayment.objects.select_related("requisition"):
        blocked = _requisition_document_blockers(obj.requisition)
        yield Candidate(obj, "evidence", RetentionPolicy.RecordType.REQUISITION,
                        obj.evidence_original_name, obj.requisition.title, obj.requisition.updated_at, blocked)
    for obj in SupplierQuoteAttachment.objects.select_related("quote__invitation__solicitation__requisition"):
        req = obj.quote.invitation.solicitation.requisition
        yield Candidate(obj, "file", RetentionPolicy.RecordType.REQUISITION,
                        obj.original_name, req.title, req.updated_at, [])
    for obj in SupplierInvoice.objects.select_related("requisition", "contract"):
        req = obj.requisition
        blocked = []
        if obj.status not in {obj.Status.VERIFIED, obj.Status.REJECTED}:
            blocked.append("invoice is not finally reviewed")
        if obj.status == obj.Status.VERIFIED and req.payment_status != "PAID":
            blocked.append("invoice is unpaid")
        if obj.match_status == obj.MatchStatus.MISMATCH or obj.status == obj.Status.ON_HOLD:
            blocked.append("invoice is disputed or on hold")
        if obj.status == obj.Status.REJECTED and obj.decided_at:
            activity = obj.decided_at
        else:
            activity = obj.updated_at
        if obj.contract_id:
            blocked.extend(_contract_blockers(obj.contract))
            record_type = RetentionPolicy.RecordType.CONTRACT
            owner, activity = obj.contract.title, max(activity, obj.contract.updated_at)
        else:
            if req.is_legal_hold:
                blocked.append("requisition is on legal hold")
            if req.status not in {"REJECTED", "RECEIVED", "DELIVERED", "VERIFIED"}:
                blocked.append("requisition is still active")
            record_type = RetentionPolicy.RecordType.REQUISITION
            owner, activity = req.title, max(activity, req.updated_at)
        yield Candidate(obj, "document", record_type,
                        obj.invoice_number, owner, activity, blocked)
    for obj in SupplierDocument.objects.select_related("supplier"):
        supplier = obj.supplier
        blocked = []
        if supplier.status not in {Supplier.Status.INACTIVE, Supplier.Status.REJECTED}:
            blocked.append("supplier is active or under review")
        if obj.status == obj.Status.PENDING_REVIEW:
            blocked.append("supplier document review is pending")
        if supplier.purchase_orders.filter(requisition__is_legal_hold=True).exists() or supplier.purchase_orders.filter(requisition__status__in=["DRAFT", "SUBMITTED", "RETURNED_FOR_REVISION", "APPROVED", "DISPUTED"]).exists():
            blocked.append("supplier has active purchase records")
        if supplier.invoices.exclude(status="REJECTED").exists():
            blocked.append("supplier has invoices requiring retention")
        activity = max(obj.reviewed_at or obj.uploaded_at, supplier.updated_at)
        yield Candidate(obj, "file", RetentionPolicy.RecordType.SUPPLIER,
                        obj.original_name, supplier.name, activity, blocked)

    for obj in ContractDocument.objects.select_related("contract"):
        yield _contract_candidate(obj, obj.contract, "file", obj.title)
    for obj in ServiceEvidence.objects.select_related("contract"):
        blocked = _contract_blockers(obj.contract)
        if obj.status in {"PENDING", "RETURNED"}:
            blocked.append("service evidence review is not final")
        yield Candidate(obj, "file", RetentionPolicy.RecordType.CONTRACT,
                        obj.title, obj.contract.title, max(obj.contract.updated_at, obj.reviewed_at or obj.created_at), blocked)

    for obj in CatalogueSubmission.objects.all():
        blocked = [] if obj.status in {"Approved", "Rejected"} else ["catalogue submission is not final"]
        from django.db.models import Max
        activity = max(obj.reviewed_at or obj.created_at, obj.revisions.aggregate(updated=Max("updated_at"))["updated"] or obj.created_at)
        yield Candidate(obj, "source_file", RetentionPolicy.RecordType.CATALOGUE_SUBMISSION,
                        obj.source_name, "Catalogue submission", activity, blocked)

    for obj in BudgetSubmission.objects.select_related("financial_year", "school"):
        blocked = []
        if not obj.financial_year.is_closed:
            blocked.append("financial year is still open")
        if str(obj.status).lower() not in {"approved", "rejected", "closed", "final", "approved finance", "rejected finance"}:
            blocked.append("budget submission is not final")
        yield Candidate(obj, "source_file", RetentionPolicy.RecordType.BUDGET_SUBMISSION,
                        obj.title, obj.school.name if obj.school_id else "Budget submission", obj.updated_at, blocked)

    for obj in DocumentTemplateFile.objects.all():
        from .models import SystemSetting
        referenced = False
        for setting in SystemSetting.objects.filter(key__startswith="workspace.", is_secret=False).only("value", "value_type"):
            try:
                value = setting.cast_value()
            except (TypeError, ValueError):
                continue
            record = value.get("record", {}) if isinstance(value, dict) else {}
            if str(record.get("details", {}).get("file_id")) == str(obj.pk) and record.get("status") != "Inactive" and value.get("tab") == "Document templates":
                referenced = True
                break
        yield Candidate(obj, "file", RetentionPolicy.RecordType.DOCUMENT_TEMPLATE,
                        obj.original_name, "Document template", obj.created_at,
                        ["template is used by an active configuration"] if referenced else [])

    for obj in AuditEvidence.objects.select_related("content_type"):
        owner_obj = obj.content_object
        if isinstance(owner_obj, AuditFinding):
            closed = owner_obj.status == AuditFinding.Status.CLOSED
            title, activity = owner_obj.title, owner_obj.updated_at
        elif isinstance(owner_obj, AuditException):
            closed = owner_obj.status in {AuditException.Status.RESOLVED, AuditException.Status.CLOSED}
            title, activity = owner_obj.exception_type, owner_obj.updated_at
        elif isinstance(owner_obj, AuditIssueReply):
            closed = owner_obj.issue.status == AuditFinding.Status.CLOSED
            title, activity = owner_obj.issue.title, owner_obj.issue.updated_at
        else:
            continue
        yield Candidate(obj, "file", RetentionPolicy.RecordType.AUDIT_RECORD,
                        obj.original_name, title, activity,
                        [] if closed else ["audit record is still open"])

    for obj in _other_requisition_files():
        yield obj

    for obj in _store_discrepancy_files():
        yield obj


def _requisition_document_blockers(req):
    from configuration.services import ARCHIVABLE_STATUSES
    blocked = []
    if req.status not in ARCHIVABLE_STATUSES:
        blocked.append("requisition is still active")
    if req.status != "REJECTED" and req.payment_status != "PAID":
        blocked.append("requisition is unpaid")
    if req.is_legal_hold:
        blocked.append("requisition is on legal hold")
    if req.specification_delegations.filter(status="PENDING").exists():
        blocked.append("specification delegation is pending")
    return blocked


def _inactive_supplier(supplier):
    return supplier.status in {"INACTIVE", "REJECTED"}


def _other_requisition_files():
    from requisitions.models import Requisition
    from configuration.services import ARCHIVABLE_STATUSES
    for req in Requisition.objects.prefetch_related("attachments", "payments", "invoices", "solicitations__prepared_quotation", "solicitations__invitations__quote__attachments"):
        blocked = []
        if req.status not in ARCHIVABLE_STATUSES:
            blocked.append("requisition is still active")
        if req.status != "REJECTED" and req.payment_status != "PAID":
            blocked.append("requisition is unpaid")
        if req.is_legal_hold:
            blocked.append("requisition is on legal hold")
        if req.specification_delegations.filter(status="PENDING").exists():
            blocked.append("specification delegation is pending")
        for solicitation in req.solicitations.all():
            for invitation in solicitation.invitations.all():
                quote = getattr(invitation, "quote", None)
                if quote:
                    for attachment in quote.attachments.all():
                        yield Candidate(attachment, "file", RetentionPolicy.RecordType.REQUISITION,
                                        attachment.original_name, req.title, req.updated_at, blocked)


def _store_discrepancy_files():
    from stores.models import DiscrepancyPhoto, DeliveryDiscrepancy
    for obj in DiscrepancyPhoto.objects.select_related("discrepancy__receipt__purchase_order__requisition"):
        discrepancy = obj.discrepancy
        req = discrepancy.receipt.purchase_order.requisition
        blocked = []
        if discrepancy.status != DeliveryDiscrepancy.Status.RESOLVED:
            blocked.append("delivery discrepancy is open")
        if req.is_legal_hold or req.status not in {"REJECTED", "RECEIVED", "DELIVERED", "VERIFIED"} or (req.status != "REJECTED" and req.payment_status != "PAID"):
            blocked.append("related requisition is active, unpaid, or on legal hold")
        yield Candidate(obj, "file", RetentionPolicy.RecordType.DELIVERY_DISCREPANCY,
                        obj.original_name, req.title, max(req.updated_at, discrepancy.updated_at), blocked)


def _contract_blockers(contract):
    from configuration.services import organisation_today
    blocked = []
    if contract.status not in {contract.Status.REJECTED, contract.Status.TERMINATED, contract.Status.CLOSED} and contract.end_date >= organisation_today():
        blocked.append("contract is active or not expired")
    if contract.milestones.filter(completed_at__isnull=True).exists():
        blocked.append("contract has incomplete milestones")
    if contract.evidence.filter(status__in=["PENDING", "RETURNED"]).exists():
        blocked.append("contract evidence is awaiting action")
    if contract.invoices.filter(status="ON_HOLD").exists():
        blocked.append("contract has an invoice on hold")
    if contract.invoices.exclude(status__in=["REJECTED", "VERIFIED"]).exists():
        blocked.append("contract has an invoice awaiting review")
    if contract.invoices.filter(status="VERIFIED").exists() and contract.requisition_id and contract.requisition.payment_status != "PAID":
        blocked.append("contract invoice is unpaid")
    if contract.requisition_id and contract.requisition.payment_status != "PAID" and contract.status not in {contract.Status.REJECTED, contract.Status.TERMINATED}:
        blocked.append("contract requisition is unpaid")
    return blocked


def _contract_candidate(obj, contract, field_name, title):
    return Candidate(obj, field_name, RetentionPolicy.RecordType.CONTRACT,
                     title, contract.title, max(contract.updated_at, contract.invoices.aggregate(activity=__import__("django.db.models", fromlist=["Max"]).Max("updated_at"))["activity"] or contract.updated_at), _contract_blockers(contract))


def candidate_records(*, include_blocked=True):
    today = organisation_today()
    files = []
    policies = {p.record_type: p for p in RetentionPolicy.objects.all()}
    seen = set()
    for candidate in _candidates():
        file_field = getattr(candidate.obj, candidate.field_name)
        if not file_field or not file_field.name:
            continue
        ct = ContentType.objects.get_for_model(candidate.obj, for_concrete_model=False)
        identity = (ct.pk, candidate.obj.pk, candidate.field_name)
        if identity in seen:
            continue
        seen.add(identity)
        entry, _ = ArchivedDocument.objects.get_or_create(
            content_type=ct, object_id=candidate.obj.pk, field_name=candidate.field_name,
            defaults={"record_type": candidate.record_type, "original_name": candidate.title,
                      "storage_name": file_field.name},
        )
        entry.record_type = candidate.record_type
        entry.storage_name = file_field.name
        if candidate.title and not entry.original_name:
            entry.original_name = candidate.title
        entry.save(update_fields=["record_type", "storage_name", "original_name"])
        policy = policies.get(candidate.record_type)
        evaluation = evaluate_record_retention(candidate.record_type, candidate.last_activity, policy=policy, today=today)
        reasons = list(candidate.blocked) + evaluation["reasons"]
        if entry.archived_at:
            reasons.append("already archived")
        row = {"id": entry.pk, "record_type": entry.record_type,
               "record_type_display": dict(RetentionPolicy.RecordType.choices).get(entry.record_type, entry.record_type),
               "title": candidate.title or entry.original_name, "owner": candidate.owner,
               "original_name": entry.original_name, "archived_at": entry.archived_at,
               "archived_by": entry.archived_by_id, "archive_reason": entry.archive_reason,
               "eligible": not reasons, "reasons": reasons,
               "retention_years": evaluation["retention_years"], "age_days": evaluation["age_days"],
               "eligible_on": evaluation["eligible_on"], "last_activity_at": candidate.last_activity,
               "is_archived": bool(entry.archived_at)}
        if include_blocked or row["eligible"]:
            files.append(row)
    return files


def _entry(pk):
    try:
        return ArchivedDocument.objects.select_related("content_type", "archived_by").get(pk=pk)
    except ArchivedDocument.DoesNotExist:
        raise NotFound("Archived document record not found.") from None


@transaction.atomic
def archive_document(pk, user, reason=""):
    entry = _entry(pk)
    if entry.archived_at:
        raise ValidationError({"detail": "This document is already archived."})
    entry = ArchivedDocument.objects.select_for_update().select_related("content_type").get(pk=entry.pk)
    candidate = next((item for item in _candidates() if item.obj._meta.concrete_model == entry.content_type.model_class()._meta.concrete_model and item.obj.pk == entry.object_id and item.field_name == entry.field_name), None)
    if candidate is None:
        raise NotFound("The source document no longer exists.")
    rows = {row["id"]: row for row in candidate_records(include_blocked=True)}
    row = rows.get(entry.pk)
    if not row or not row["eligible"]:
        raise ValidationError({"detail": "This document cannot be archived: " + "; ".join(row["reasons"] if row else ["no longer eligible"]) + "."})
    source, destination = FileSystemStorage(), archive_storage()
    name = getattr(candidate.obj, entry.field_name).name
    expected = copy_verified(source, destination, name)
    entry.record_type = candidate.record_type
    entry.storage_name = name
    entry.original_name = entry.original_name or candidate.title
    entry.archived_at = timezone.now()
    entry.archived_by = user
    entry.archive_reason = reason
    entry.save()
    transaction.on_commit(lambda: _delete_verified(source, destination, name, expected))
    return entry


@transaction.atomic
def restore_document(pk, user):
    entry = _entry(pk)
    if not entry.archived_at:
        raise ValidationError({"detail": "This document is not archived."})
    source, destination = archive_storage(), FileSystemStorage()
    expected = copy_verified(source, destination, entry.storage_name)
    entry.archived_at = None
    entry.archived_by = None
    entry.archive_reason = ""
    entry.save(update_fields=["archived_at", "archived_by", "archive_reason"])
    transaction.on_commit(lambda: _delete_verified(source, destination, entry.storage_name, expected))
    return entry


def _delete_verified(source, destination, name, expected):
    try:
        if source.exists(name) and fingerprint(source, name) == expected and fingerprint(destination, name) == expected:
            source.delete(name)
    except (OSError, ValueError):
        import logging
        logging.getLogger(__name__).exception("Verified archive duplicate cleanup failed: %s", name)

