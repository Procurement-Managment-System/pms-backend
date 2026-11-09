"""Catalogue extraction, validation and independent Finance publication."""

import csv
import io
import re
from itertools import islice
from pathlib import Path
from zipfile import ZipFile, BadZipFile
from xml.etree import ElementTree

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from pypdf.errors import PdfReadError

from core.permissions import FINANCE_ROLE_PATTERN
from core.record_codes import reserve_record_codes
from .models import CatalogueCategory, CatalogueItem, CatalogueSubmission


def finance_users():
    return (
        get_user_model()
        .objects.filter(is_active=True, groups__name__iregex=FINANCE_ROLE_PATTERN)
        .distinct()
    )


def is_finance(user):
    return bool(
        user.is_authenticated
        and user.is_active
        and finance_users().filter(pk=user.pk).exists()
    )


def published_items():
    return CatalogueItem.objects.filter(
        is_active=True, review_status="Approved"
    ).filter(Q(category_record__isnull=True) | Q(category_record__is_active=True))


def extract_rows(upload):
    """Read explicitly headed tables; never infer category assignments from prose."""
    if upload.size > 10 * 1024 * 1024:
        raise ValidationError({"file": "Use a file smaller than 10 MB."})
    extension = Path(upload.name).suffix.lower()
    try:
        if extension == ".csv":
            content = upload.read().decode("utf-8-sig")
            try:
                dialect = csv.Sniffer().sniff(content[:8192], delimiters=",;\t")
            except csv.Error:
                dialect = csv.excel
            table = list(islice(csv.reader(io.StringIO(content), dialect), 2002))
        elif extension in {".xlsx", ".docx"}:
            with ZipFile(upload) as archive:
                if (
                    sum(info.file_size for info in archive.infolist())
                    > 40 * 1024 * 1024
                ):
                    raise ValidationError(
                        {"file": "The document is too large when unpacked."}
                    )
                if extension == ".docx":
                    root = ElementTree.fromstring(archive.read("word/document.xml"))
                    ns = {
                        "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                    }
                    table = [
                        [
                            " ".join(
                                "".join(paragraph.itertext()).strip()
                                for paragraph in cell.findall("w:p", ns)
                            )
                            for cell in row.findall("w:tc", ns)
                        ]
                        for row in root.findall(".//w:tr", ns)
                    ]
            if extension == ".xlsx":
                from openpyxl import load_workbook

                upload.seek(0)
                workbook = load_workbook(upload, read_only=True, data_only=True)
                try:
                    sheet = workbook.worksheets[0]
                    if sheet.max_row and sheet.max_row > 2001:
                        raise ValidationError(
                            {"file": "Use at most 2,000 rows per upload."}
                        )
                    table = list(islice(sheet.iter_rows(values_only=True), 2002))
                finally:
                    workbook.close()
        elif extension == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(upload)
            if reader.is_encrypted or len(reader.pages) > 100:
                raise ValidationError(
                    {"file": "Use an unencrypted PDF with at most 100 pages."}
                )
            text = "\n".join(
                page.extract_text(extraction_mode="layout") or ""
                for page in reader.pages
            )
            if not text.strip():
                raise ValidationError(
                    {
                        "file": "This PDF has no selectable text. Export its table as Excel or CSV."
                    }
                )
            table = [
                re.split(r"\s*\|\s*|\t| {2,}", line.strip())
                for line in text.splitlines()
                if line.strip()
            ]
        else:
            raise ValidationError(
                {
                    "file": "Upload CSV, Excel (.xlsx), Word (.docx), or a text-based PDF."
                }
            )
    except ValidationError:
        raise
    except (
        ValueError,
        KeyError,
        BadZipFile,
        UnicodeError,
        csv.Error,
        ElementTree.ParseError,
        PdfReadError,
        OSError,
    ) as exc:
        raise ValidationError(
            {
                "file": "The document could not be read. Check its format and table headings."
            }
        ) from exc
    finally:
        upload.seek(0)
    table = [row for row in table if any(str(cell or "").strip() for cell in row)]
    if not table or len(table) > 2001:
        raise ValidationError({"file": "Include a header and at most 2,000 rows."})
    aliases = {
        "category name": "category",
        "item name": "name",
        "item": "name",
        "item code": "code",
        "item type": "type",
    }
    headers = [
        aliases.get(str(cell or "").strip().lower(), str(cell or "").strip().lower())
        for cell in table[0]
    ]
    if "category" not in headers or "name" not in headers:
        raise ValidationError(
            {
                "file": "Include Category and Item columns. Optional columns: Type, Description, Code. Use one item per row."
            }
        )
    return normalize_rows(
        [
            dict(zip(headers, [str(cell or "").strip() for cell in row]))
            for row in table[1:]
            if [
                aliases.get(
                    str(cell or "").strip().lower(), str(cell or "").strip().lower()
                )
                for cell in row
            ]
            != headers
        ]
    )


def normalize_rows(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2000:
        raise ValidationError({"rows": "Include between 1 and 2,000 rows."})
    if any(not isinstance(row, dict) for row in rows):
        raise ValidationError({"rows": "Each entry must be a table row."})

    def values(key):
        return {str(row.get(key, "") or "").strip().lower() for row in rows}

    item_ids = {
        row["item_id"]
        for row in rows
        if type(row.get("item_id")) is int and 0 < row["item_id"] <= 9223372036854775807
    }
    existing_items = list(
        CatalogueItem.objects.annotate(
            lower_name=Lower("name"), lower_code=Lower("code")
        ).filter(
            Q(lower_name__in=values("name") - {""})
            | Q(lower_code__in=values("code") - {""})
            | Q(pk__in=item_ids)
        )
    )
    by_id = {item.pk: item for item in existing_items}
    by_name, by_code = {}, {}
    for item in existing_items:
        by_name.setdefault(item.name.casefold(), []).append(item)
        if item.code:
            by_code.setdefault(item.code.casefold(), []).append(item)
    existing_categories = {
        category.name.casefold(): category
        for category in CatalogueCategory.objects.annotate(
            lower_name=Lower("name")
        ).filter(lower_name__in=values("category"))
    }
    result, seen, seen_codes, category_types, category_names = [], set(), set(), {}, {}
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValidationError({"rows": f"Row {index}: expected a table row."})
        clean = {
            key: str(row.get(key, "") or "").strip()
            for key in ("category", "name", "description", "code", "type")
        }
        item_id = row.get("item_id")
        target = None
        if item_id is not None:
            if (
                not isinstance(item_id, int)
                or isinstance(item_id, bool)
                or item_id <= 0
                or item_id > 9223372036854775807
            ):
                raise ValidationError(
                    {"rows": f"Row {index}: invalid item identifier."}
                )
            target = by_id.get(item_id)
            if (
                target is None
                or target.review_status != "Approved"
                or not clean["name"]
            ):
                raise ValidationError(
                    {"rows": f"Row {index}: the approved item no longer exists."}
                )
            clean["item_id"] = target.pk
            if not isinstance(row.get("is_active", True), bool):
                raise ValidationError({"rows": f"Row {index}: invalid active status."})
            clean["is_active"] = row.get("is_active", True)
            clean["code"] = clean["code"] or target.code
        clean["type"] = {"": "goods", "good": "goods", "service": "services"}.get(
            clean["type"].lower(), clean["type"].lower()
        )
        if (
            not clean["category"]
            or len(clean["category"]) > 100
            or len(clean["name"]) > 200
            or len(clean["code"]) > 100
            or len(clean["description"]) > 10000
            or clean["type"] not in {"goods", "services"}
        ):
            raise ValidationError(
                {
                    "rows": f"Row {index}: provide a category, a valid Goods/Services type, and names within the allowed length."
                }
            )
        category = clean["category"].casefold()
        clean["category"] = category_names.setdefault(category, clean["category"])
        if category in category_types and category_types[category] != clean["type"]:
            raise ValidationError(
                {"rows": f"Row {index}: a category cannot mix goods and services."}
            )
        category_types[category] = clean["type"]
        key = clean["name"].casefold() if clean["name"] else f"category:{category}"
        if key in seen:
            raise ValidationError(
                {"rows": f"Row {index}: duplicate item or category-only row."}
            )
        seen.add(key)
        existing = existing_categories.get(category)
        if existing and (existing.type != clean["type"] or not existing.is_active):
            raise ValidationError(
                {
                    "rows": f"Row {index}: category type differs or the category is inactive."
                }
            )
        matches = by_name.get(clean["name"].casefold(), []) + by_code.get(
            clean["code"].casefold(), []
        )
        if clean["name"] and any(
            item.pk != (target.pk if target else None) for item in matches
        ):
            raise ValidationError(
                {
                    "rows": f"Row {index}: this item name or code already exists. Existing items are not overwritten by an import."
                }
            )
        if clean["code"] and clean["code"].casefold() in seen_codes:
            raise ValidationError({"rows": f"Row {index}: duplicate item code."})
        result.append(clean)
        seen_codes.add(clean["code"].casefold())
    return result


@transaction.atomic
def submit_catalogue(request, rows, upload=None):
    user = request.user
    if (
        not user.is_authenticated
        or not user.is_active
        or not (user.is_staff or user.is_superuser)
    ):
        raise PermissionDenied(
            "Only an active system administrator can submit catalogue changes."
        )
    reviewers = list(finance_users().exclude(pk=user.pk))
    if not reviewers:
        raise ValidationError(
            {
                "detail": "Assign an active Finance reviewer other than yourself before sending this catalogue."
            }
        )
    normalized = normalize_rows(rows)
    # Serialize all catalogue proposals to protect generated and supplied codes.
    from configuration.models import RecordCodeSequence

    RecordCodeSequence.objects.get_or_create(prefix="ITM")
    RecordCodeSequence.objects.select_for_update().get(prefix="ITM")
    normalized = normalize_rows(normalized)
    pending = list(
        CatalogueSubmission.objects.filter(status="Pending").values_list(
            "rows", flat=True
        )
    )
    pending_names = {
        row["name"].casefold() for batch in pending for row in batch if row["name"]
    }
    pending_codes = {
        row["code"].casefold() for batch in pending for row in batch if row["code"]
    }
    pending_ids = {
        row.get("item_id") for batch in pending for row in batch if row.get("item_id")
    }
    for row in normalized:
        if row["name"] and (
            row["name"].casefold() in pending_names
            or row["code"]
            and row["code"].casefold() in pending_codes
            or row.get("item_id") in pending_ids
        ):
            raise ValidationError(
                {
                    "rows": "An item in this submission is already awaiting Finance review."
                }
            )
        if row.get("item_id"):
            from audit.services import snapshot

            row["baseline"] = snapshot(
                CatalogueItem.objects.select_for_update().get(pk=row["item_id"])
            )
    submission = CatalogueSubmission.objects.create(
        submitted_by=user,
        rows=normalized,
        source_name=Path(upload.name).name[:255] if upload else "Manual entry",
    )
    generated = iter(
        reserve_record_codes(
            "item",
            sum(bool(row["name"] and not row["code"]) for row in normalized),
            for_proposal=True,
        )
    )
    for row in normalized:
        if row["name"] and not row["code"]:
            row["code"] = next(generated)
    submission.rows = normalized
    submission.save(update_fields=["rows"])
    if upload:
        submission.source_file.save(Path(upload.name).name, upload)
    from notifications.services import notify_user
    from notifications.models import NotificationEvent

    for reviewer in reviewers:
        notify_user(
            reviewer,
            event=NotificationEvent.APPROVAL_REQUEST,
            title="Catalogue awaiting Finance approval",
            message=f"{user.get_full_name() or user.get_username()} submitted {len(normalized)} catalogue rows. Review them in the Finance approval queue.",
            related=submission,
        )
    from audit.services import record_audit

    record_audit(
        action="create",
        module="catalogue",
        request=request,
        instance=submission,
        details="Catalogue sent for independent Finance approval.",
    )
    return submission


@transaction.atomic
def review_catalogue(request, pk, decision, note):
    submission = CatalogueSubmission.objects.select_for_update().get(pk=pk)
    if not is_finance(request.user) or request.user.pk == submission.submitted_by_id:
        raise PermissionDenied(
            "An independent Finance user must review this catalogue."
        )
    if submission.status != "Pending":
        raise ValidationError({"detail": "This catalogue has already been reviewed."})
    if (
        decision not in {"approve", "reject"}
        or decision == "reject"
        and not note.strip()
    ):
        raise ValidationError(
            {"detail": "Choose approve or reject. Rejection requires a reason."}
        )
    if decision == "approve":
        from configuration.models import RecordCodeSequence

        for prefix in ("ITM", "CAT"):
            RecordCodeSequence.objects.get_or_create(prefix=prefix)
            RecordCodeSequence.objects.select_for_update().get(prefix=prefix)
        from audit.services import snapshot

        target_ids = [row["item_id"] for row in submission.rows if row.get("item_id")]
        targets = {
            item.pk: item
            for item in CatalogueItem.objects.select_for_update().filter(
                pk__in=target_ids
            )
        }
        for row in submission.rows:
            if row.get("item_id"):
                current = targets.get(row["item_id"])
                if current is None or snapshot(current) != row.get("baseline"):
                    raise ValidationError(
                        {
                            "detail": "A saved item changed after this submission. Reject it and submit the updated catalogue again."
                        }
                    )
        rows = normalize_rows(submission.rows)
        names = {row["category"].lower() for row in rows}
        categories = {
            category.name.casefold(): category
            for category in CatalogueCategory.objects.select_for_update()
            .annotate(lower_name=Lower("name"))
            .filter(lower_name__in=names)
        }
        new_categories = {}
        for row in rows:
            key = row["category"].casefold()
            if key not in categories and key not in new_categories:
                new_categories[key] = CatalogueCategory(
                    name=row["category"], type=row["type"]
                )
            if key in new_categories and not row["name"]:
                new_categories[key].description = row["description"]
        codes = reserve_record_codes("category", len(new_categories))
        for category, code in zip(new_categories.values(), codes):
            category.code = code
        CatalogueCategory.objects.bulk_create(
            list(new_categories.values()), batch_size=500
        )
        categories.update(new_categories)
        new_items, edited_items = [], []
        for row in rows:
            category = categories[row["category"].casefold()]
            if not category.is_active or category.type != row["type"]:
                raise ValidationError(
                    {
                        "detail": "A category changed after submission. Review its status and type before approving."
                    }
                )
            if row["name"]:
                values = dict(
                    name=row["name"],
                    description=row["description"],
                    code=row["code"],
                    type=row["type"],
                    category=category.name,
                    category_record=category,
                    review_status="Approved",
                    is_active=row.get("is_active", True),
                )
                if row.get("item_id"):
                    item = targets[row["item_id"]]
                    for key, value in values.items():
                        setattr(item, key, value)
                    item.updated_at = timezone.now()
                    edited_items.append(item)
                else:
                    new_items.append(CatalogueItem(**values))
        CatalogueItem.objects.bulk_create(new_items, batch_size=500)
        if edited_items:
            CatalogueItem.objects.bulk_update(
                edited_items,
                [
                    "name",
                    "description",
                    "code",
                    "type",
                    "category",
                    "category_record",
                    "review_status",
                    "is_active",
                    "updated_at",
                ],
                batch_size=500,
            )
    submission.status = "Approved" if decision == "approve" else "Rejected"
    submission.reviewed_by = request.user
    submission.review_note = note.strip()
    submission.reviewed_at = timezone.now()
    submission.save(
        update_fields=["status", "reviewed_by", "review_note", "reviewed_at"]
    )
    from notifications.models import Notification

    Notification.objects.filter(
        related_type=submission._meta.label,
        related_id=str(submission.pk),
        resolved_at__isnull=True,
    ).update(resolved_at=timezone.now())
    from notifications.services import notify_user

    notify_user(
        submission.submitted_by,
        title=f"Catalogue {submission.status.lower()}",
        message=submission.review_note
        or "The approved categories and items are now available in Item Categorization.",
        related=submission,
    )
    from audit.services import record_audit

    record_audit(
        action="update",
        module="catalogue",
        request=request,
        instance=submission,
        details=f"Finance {submission.status.lower()} catalogue submission.",
    )
    return submission
