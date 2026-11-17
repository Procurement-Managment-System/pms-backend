"""Catalogue extraction, validation and independent Finance publication."""

import re
from pathlib import Path

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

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
    eligible = CatalogueItem.objects.filter(
        is_active=True, review_status="Approved"
    ).filter(
        Q(categories__is_active=True)
        | Q(categories__isnull=True, category_record__isnull=True)
        | Q(categories__isnull=True, category_record__is_active=True)
    )
    # Keep the outer query free of DISTINCT so callers can lock an item safely.
    return CatalogueItem.objects.filter(pk__in=eligible.values('pk')).prefetch_related('categories')


@transaction.atomic
def delete_category(request, pk):
    """Remove a category and retire only items with no surviving category."""
    from core.permissions import IsStrictSystemAdmin
    from rest_framework.exceptions import NotFound
    from configuration.models import RecordCodeSequence
    from audit.services import record_audit, snapshot, diff
    if not IsStrictSystemAdmin().has_permission(request, None):
        raise PermissionDenied('Only a system administrator can delete categories.')
    # Match publication lock order so deletion and approval cannot race.
    for prefix in ('ITM', 'CAT'):
        RecordCodeSequence.objects.get_or_create(prefix=prefix)
        RecordCodeSequence.objects.select_for_update().get(prefix=prefix)
    category = CatalogueCategory.objects.select_for_update().filter(pk=pk, is_active=True).first()
    if not category:
        raise NotFound('This category has already been removed.')
    ids = CatalogueItem.objects.filter(Q(categories=category) | Q(category_record=category)
        | Q(category__iexact=category.name)).values('pk')
    items = CatalogueItem.objects.select_for_update().filter(pk__in=ids).order_by('pk')
    removed, retained = 0, 0
    for item in items:
        before = snapshot(item)
        item.categories.remove(category)
        remaining = list(item.categories.filter(is_active=True).order_by('pk'))
        if item.category_record_id and item.category_record_id != category.pk:
            primary = CatalogueCategory.objects.filter(pk=item.category_record_id, is_active=True).first()
            if primary and primary not in remaining:
                remaining.insert(0, primary)
        if not remaining and item.category and item.category.casefold() != category.name.casefold():
            remaining = list(CatalogueCategory.objects.filter(name__iexact=item.category, is_active=True))
        if remaining:
            primary = next((entry for entry in remaining if entry.pk == item.category_record_id), remaining[0])
            item.category_record, item.category = primary, primary.name
            item.categories.add(*remaining)
            retained += 1
        else:
            item.is_active = False
            item.category_record, item.category = None, ''
            removed += 1
        item.save(update_fields=['category_record', 'category', 'is_active', 'updated_at'])
        record_audit(action='update' if remaining else 'delete', module='catalogue', request=request,
            instance=item, details=f'Removed category {category.name}; ' + ('item kept in remaining categories.' if remaining else 'item removed from catalogue.'),
            changes=diff(before, snapshot(item)))
    record_audit(action='delete', module='catalogue', request=request, instance=category,
        details=f'Category removed: {category.name}. {removed} items removed; {retained} shared items retained.',
        changes={'category': {'from': snapshot(category), 'to': None}})
    category.delete()


def catalogue_cover(submission):
    from approvals.routing import covered_assignments
    return covered_assignments(finance_users(), area='catalogue', excluded=[submission.submitted_by_id])


def can_review_catalogue(user, submission):
    return bool(submission.status == 'Pending' and user.is_active and user.pk in [actor.pk for _, actor, _ in catalogue_cover(submission)])


def extract_rows(upload):
    """Read explicitly headed tables; never infer category assignments from prose."""
    from core.document_tables import read_document_table

    if Path(upload.name).suffix.lower() == '.xlsx':
        from .workbook_import import read_workbook
        rows, report = read_workbook(upload)
        upload.catalogue_import_report = report
        return normalize_rows(rows)

    table = read_document_table(upload)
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
        ).prefetch_related('categories', 'category_record')
    )
    by_id = {item.pk: item for item in existing_items}
    by_name, by_code = {}, {}
    for item in existing_items:
        by_name.setdefault(item.name.casefold(), []).append(item)
        if item.code:
            by_code.setdefault(item.code.casefold(), []).append(item)
    category_values = values('category')
    for row in rows:
        if isinstance(row.get('categories'), list):
            category_values.update(str(name).strip().lower() for name in row['categories'])
    existing_categories = {
        category.name.casefold(): category
        for category in CatalogueCategory.objects.annotate(
            lower_name=Lower("name")
        ).filter(lower_name__in=category_values)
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
        if item_id is None and clean['name']:
            matches = {item.pk: item for item in (
                by_name.get(clean['name'].casefold(), []) + by_code.get(clean['code'].casefold(), []))}
            if matches:
                if len(matches) != 1:
                    raise ValidationError({'rows': f'Row {index}: the item name and code match different items. Check this row.'})
                existing_item = next(iter(matches.values()))
                if existing_item.name.casefold() != clean['name'].casefold() or existing_item.review_status != 'Approved':
                    raise ValidationError({'rows': f'Row {index}: this code belongs to another item. Check the item name.'})
                if clean['type'].lower() not in {'', 'good', 'service', existing_item.type} or (
                    clean['type'].lower() == 'good' and existing_item.type != 'goods'
                ) or (clean['type'].lower() == 'service' and existing_item.type != 'services'):
                    raise ValidationError({'rows': f'Row {index}: this item is already registered with a different type.'})
                # Reuse one item and its confirmed code; imports add memberships,
                # never replace its saved description or remove other categories.
                incoming = row.get('categories', [clean['category']])
                if not isinstance(incoming, list):
                    raise ValidationError({'rows': f'Row {index}: provide a list of category names.'})
                saved_categories = [entry.name for entry in existing_item.categories.all() if entry.is_active]
                if existing_item.category_record_id and existing_item.category_record.is_active:
                    saved_categories.insert(0, existing_item.category_record.name)
                elif existing_item.category and not saved_categories:
                    saved_categories.append(existing_item.category)
                row = {**row, 'categories': [*saved_categories, *incoming], 'is_active': True}
                clean.update(name=existing_item.name, code=existing_item.code,
                    description=existing_item.description, type=existing_item.type)
                item_id = existing_item.pk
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
        supplied_categories = row.get('categories', [clean['category']])
        if not isinstance(supplied_categories, list) or len(supplied_categories) > 100:
            raise ValidationError({'rows': f'Row {index}: provide at most 100 category names.'})
        names = [clean['category']] + supplied_categories
        linked_categories = []
        for name in names:
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
                raise ValidationError({'rows': f'Row {index}: invalid category name.'})
            name = name.strip()
            category = name.casefold()
            name = category_names.setdefault(category, name)
            if name in linked_categories:
                continue
            if category in category_types and category_types[category] != clean['type']:
                raise ValidationError({'rows': f'Row {index}: a category cannot mix goods and services.'})
            category_types[category] = clean['type']
            existing = existing_categories.get(category)
            if existing and (existing.type != clean['type'] or not existing.is_active):
                raise ValidationError({'rows': f'Row {index}: category type differs or the category is inactive.'})
            linked_categories.append(name)
        clean['category'] = linked_categories[0]
        if 'categories' in row or len(linked_categories) > 1:
            clean['categories'] = linked_categories
        category = clean['category'].casefold()
        key = clean["name"].casefold() if clean["name"] else f"category:{category}"
        if key in seen:
            previous = next(entry for entry in result if (entry['name'].casefold() if entry['name'] else f"category:{entry['category'].casefold()}") == key)
            if previous['type'] != clean['type'] or (previous['code'] and clean['code'] and previous['code'].casefold() != clean['code'].casefold()):
                raise ValidationError({'rows': f'Row {index}: repeated item has a different type or code.'})
            previous['categories'] = list(dict.fromkeys(previous.get('categories', [previous['category']]) + linked_categories))
            if not previous['code'] and clean['code']:
                if clean['code'].casefold() in seen_codes:
                    raise ValidationError({'rows': f'Row {index}: this code is used by another item.'})
                previous['code'] = clean['code']
                seen_codes.add(clean['code'].casefold())
            continue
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
def submit_catalogue(request, rows, upload=None, revision_of=None):
    user = request.user
    if (
        not user.is_authenticated
        or not user.is_active
        or not (user.is_staff or user.is_superuser)
    ):
        raise PermissionDenied(
            "Only an active system administrator can submit catalogue changes."
        )
    from approvals.routing import covered_reviewers
    reviewers = covered_reviewers(finance_users(), area='catalogue', excluded=[user.pk])
    if not reviewers:
        raise ValidationError(
            {
                "detail": "Assign an active Finance reviewer other than yourself before sending this catalogue."
            }
        )
    normalized = normalize_rows(rows)
    if revision_of is not None:
        revision_of = CatalogueSubmission.objects.select_for_update().get(pk=revision_of.pk)
        if revision_of.status != 'Returned' or revision_of.submitted_by_id != user.pk:
            raise PermissionDenied('Only the original administrator can revise a returned submission.')
        if revision_of.revisions.filter(status='Pending').exists():
            raise ValidationError({'detail': 'This returned submission already has a revision awaiting Finance.'})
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
    locked_items = {item.pk: item for item in CatalogueItem.objects.select_for_update().filter(
        pk__in=[row['item_id'] for row in normalized if row.get('item_id')]
    ).prefetch_related('categories')}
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
                locked_items[row['item_id']]
            )
            row['baseline_categories'] = sorted(entry.pk for entry in locked_items[row['item_id']].categories.all())
    submission = CatalogueSubmission.objects.create(
        submitted_by=user,
        rows=normalized,
        source_name=Path(upload.name).name[:255] if upload else "Manual entry",
        revision_of=revision_of,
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
    elif revision_of:
        submission.source_name = revision_of.source_name
        submission.source_file = revision_of.source_file.name
        submission.save(update_fields=['source_name', 'source_file'])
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
    if request.user.pk not in [actor.pk for _, actor, _ in catalogue_cover(submission)]:
        raise PermissionDenied(
            "An independent Finance user must review this catalogue."
        )
    if submission.status != "Pending":
        raise ValidationError({"detail": "This catalogue has already been reviewed."})
    from approvals.routing import record_cover
    record_cover(request, submission, catalogue_cover(submission))
    if (
        decision not in {"approve", "reject", "return"}
        or decision in {"reject", "return"}
        and not note.strip()
    ):
        raise ValidationError(
            {"detail": "Choose approve, reject or return. Rejection and return require a reason."}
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
            ).prefetch_related('categories')
        }
        for row in submission.rows:
            if row.get("item_id"):
                current = targets.get(row["item_id"])
                if (current is None or snapshot(current) != row.get("baseline")
                    or ('baseline_categories' in row and sorted(entry.pk for entry in current.categories.all()) != row['baseline_categories'])):
                    raise ValidationError(
                        {
                            "detail": "A saved item changed after this submission. Reject it and submit the updated catalogue again."
                        }
                    )
        rows = normalize_rows(submission.rows)
        if any(row.get('item_id') and row['item_id'] not in targets for row in rows):
            raise ValidationError({'detail': 'An item was added after this upload. Return it for an updated review.'})
        names = {name.lower() for row in rows for name in row.get('categories', [row['category']])}
        categories = {
            category.name.casefold(): category
            for category in CatalogueCategory.objects.select_for_update()
            .annotate(lower_name=Lower("name"))
            .filter(lower_name__in=names)
        }
        new_categories = {}
        for row in rows:
            for name in row.get('categories', [row['category']]):
                key = name.casefold()
                if key not in categories and key not in new_categories:
                    new_categories[key] = CatalogueCategory(name=name, type=row['type'])
                if key in new_categories and not row['name']:
                    new_categories[key].description = row['description']
        codes = reserve_record_codes("category", len(new_categories))
        for category, code in zip(new_categories.values(), codes):
            category.code = code
        CatalogueCategory.objects.bulk_create(
            list(new_categories.values()), batch_size=500
        )
        categories.update(new_categories)
        new_items, edited_items, memberships = [], [], []
        for row in rows:
            linked = [categories[name.casefold()] for name in row.get('categories', [row['category']])]
            if any(not entry.is_active or entry.type != row['type'] for entry in linked):
                raise ValidationError({'detail': 'A linked category changed after submission. Review its status and type before approving.'})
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
                    item = CatalogueItem(**values)
                    new_items.append(item)
                memberships.append((item, linked))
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
        through = CatalogueItem.categories.through
        through.objects.filter(catalogueitem_id__in=[item.pk for item in edited_items]).delete()
        through.objects.bulk_create([
            through(catalogueitem_id=item.pk, cataloguecategory_id=category.pk)
            for item, linked in memberships for category in linked
        ], batch_size=500, ignore_conflicts=True)
    submission.status = {'approve': 'Approved', 'reject': 'Rejected', 'return': 'Returned'}[decision]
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
