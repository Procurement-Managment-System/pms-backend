"""Catalogue extraction, validation and independent Finance publication."""

import re
import json
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from core.permissions import FINANCE_ROLE_PATTERN, acts_as_admin
from core.record_codes import reserve_record_codes
from .models import CatalogueCategory, CatalogueItem, CatalogueSubmission


def finance_users():
    """Catalogue publication is Finance-only, not CFO or a broad local group."""
    candidates = get_user_model().objects.filter(
        is_active=True, groups__name__iregex=r"^(finance|finance officer)$"
    ).distinct()
    if not settings.PMS_SSO_ENABLED:
        return candidates
    from shared_auth.grants import FINANCE_PERMISSION, permission_codes_for_user
    ids = [user.pk for user in candidates.select_related('auth_identity')
           if FINANCE_PERMISSION in permission_codes_for_user(user)]
    return candidates.filter(pk__in=ids)


def finance_cover(submitter_id, *, excluded=()):
    from approvals.routing import covered_assignments
    excluded_ids = {submitter_id, *excluded}
    eligible = list(finance_users().exclude(pk__in=excluded_ids))
    ids = {actor.pk for actor in eligible}
    # Invalid cover leaves the eligible Finance principal responsible.
    return [(principal, actor, rule) if actor.pk in ids else (principal, principal, None)
            for principal, actor, rule in covered_assignments(
                eligible, area='catalogue', excluded=excluded_ids)]


def finance_reviewer_list(submitter_id):
    return list({actor.pk: actor for _, actor, _ in finance_cover(submitter_id)}.values())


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
    return CatalogueItem.objects.filter(pk__in=eligible.values('pk')).select_related(
        'reviewer_category', 'category_record__reviewer_category'
    ).prefetch_related('categories', 'availability')


def categories_with_item_counts(items=None):
    """Count published items in SQL without one database round trip per category."""
    from django.db.models import Count, IntegerField, OuterRef, Subquery, Value
    from django.db.models.functions import Coalesce

    counts = (items if items is not None else published_items()).filter(
        Q(categories=OuterRef('pk'))
        | Q(categories__isnull=True, category=OuterRef('name'))
    ).order_by().annotate(group=Value(1)).values('group').annotate(
        total=Count('pk', distinct=True)
    ).values('total')
    return CatalogueCategory.objects.annotate(
        published_item_count=Coalesce(Subquery(counts, output_field=IntegerField()), 0)
    )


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
    return finance_cover(submission.submitted_by_id)


def can_review_catalogue(user, submission):
    return bool(submission.status == 'Pending' and user.is_active and user.pk in [actor.pk for _, actor, _ in catalogue_cover(submission)])


def skip_saved_items(upload):
    return bool(upload) and not getattr(upload, 'catalogue_update_existing', False)


def prepare_import_rows(rows, upload):
    """Opt-in corrections keep saved identities and require normal Finance review."""
    report = upload.catalogue_import_report
    from .identity import clean_name
    for row in rows:
        if isinstance(row.get('school types'), str):
            row['school_types'] = [value.strip().lower() for value in row['school types'].split(',') if value.strip()]
        if isinstance(row.get('categories'), str):
            row['categories'] = [clean_name(value) for value in row['categories'].split('|') if clean_name(value)]
        procurement_class = row.get('procurement_class')
        if isinstance(procurement_class, str):
            normalized_class = re.sub(r'[\s-]+', '_', procurement_class.strip().casefold())
            row['procurement_class'] = {
                'academic': 'academic',
                'non_academic': 'non_academic',
                'shop_services': 'shop_services',
            }.get(normalized_class, procurement_class.strip())
        depends_on_use = row.get('classification_depends_on_use')
        if isinstance(depends_on_use, str):
            normalized_flag = depends_on_use.strip().casefold()
            if normalized_flag in {'true', 'yes', 'y', '1', 'depends on use', 'use-dependent'}:
                row['classification_depends_on_use'] = True
            elif normalized_flag in {'false', 'no', 'n', '0', ''}:
                row['classification_depends_on_use'] = False
            else:
                raise ValidationError({'file': f'Invalid use-dependent flag: {depends_on_use}.'})
    if getattr(upload, 'catalogue_update_existing', False):
        from .identity import name_key
        from core.procurement_policy import is_payroll
        saved = {}
        items = list(CatalogueItem.objects.only('id', 'name', 'code', 'unit', 'unit_price', 'description', 'is_active', 'review_status', 'category', 'type', 'school_types').prefetch_related('categories'))
        for item in items:
            saved.setdefault(name_key(item.name), []).append(item)
        result, updates = [], 0
        for row in rows:
            matches = saved.get(name_key(row.get('name')), []) if row.get('name') else []
            if len(matches) > 1:
                raise ValidationError({'file': f"Multiple saved items match {row['name']}. Resolve these duplicates first."})
            if matches:
                item = matches[0]
                if item.review_status != 'Approved':
                    report.append(f'Skipped {item.name}: already under review.')
                    continue
                row = {**row, 'item_id': item.pk, 'code': item.code, 'is_active': item.is_active,
                       'unit': row.get('unit') or item.unit,
                       'unit_price': row.get('unit_price') or (str(item.unit_price) if item.unit_price is not None else '')}
                updates += 1
            result.append(row)
        rows = result
        proposed_ids = {row.get('item_id') for row in rows}
        retired = 0
        for item in items:
            labels = [category.name for category in item.categories.all()] or [item.category]
            payroll_only = is_payroll(item.name) or labels and all(is_payroll(label) for label in labels)
            if item.pk not in proposed_ids and item.is_active and item.review_status == 'Approved' and payroll_only:
                rows.append({'item_id': item.pk, 'name': item.name, 'code': item.code, 'unit': item.unit,
                             'unit_price': str(item.unit_price) if item.unit_price is not None else '',
                             'description': item.description,
                             'type': item.type, 'category': item.category or labels[0], 'categories': labels,
                             'school_types': item.school_types, 'is_active': False})
                retired += 1
        if retired:
            report.append(f'{retired} saved payroll item(s) proposed for removal. Request history is kept.')
        report.append(f'{updates} saved item(s) prepared for Finance review. IDs and codes are kept.')
    return normalize_rows(rows, skip_existing=skip_saved_items(upload), report=report)


def extract_rows(upload):
    """Read explicitly headed tables; never infer category assignments from prose."""
    from core.document_tables import read_document_table

    if Path(upload.name).suffix.lower() == '.xlsx':
        from .workbook_import import read_workbook
        rows, report = read_workbook(upload)
        upload.catalogue_import_report = report
        return prepare_import_rows(rows, upload)

    table = read_document_table(upload)
    aliases = {
        "category name": "category",
        "item name": "name",
        "item": "name",
        "item code": "code",
        "item type": "type",
        "unit of measure": "unit",
        "unit measure": "unit",
        "uom": "unit",
        "unit price": "unit_price",
        "unit price (ugx)": "unit_price",
        "price": "unit_price",
        "price (ugx)": "unit_price",
        "unit cost": "unit_price",
        "unit cost (ugx)": "unit_price",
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
    upload.catalogue_import_report = []
    return prepare_import_rows(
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
        ], upload
    )


def parse_unit_price(value, index):
    """A row's unit price as a string of two decimals, or None when left blank."""
    from decimal import Decimal, InvalidOperation
    text = str(value if value is not None else '').replace(',', '').replace('UGX', '').strip()
    if not text:
        return None
    try:
        price = Decimal(text)
    except InvalidOperation:
        raise ValidationError({'rows': f'Row {index}: enter the unit price as a number, for example 25000.'})
    if not price.is_finite() or price <= 0 or price >= Decimal('1e12'):
        raise ValidationError({'rows': f'Row {index}: the unit price must be more than zero.'})
    return str(price.quantize(Decimal('0.01')))


def normalize_rows(rows, *, skip_existing=False, report=None, require_routing=False):
    from .identity import clean_name
    from core.procurement_policy import is_payroll
    if not isinstance(rows, list) or not (0 if skip_existing else 1) <= len(rows) <= 2000:
        raise ValidationError({"rows": "Include between 1 and 2,000 rows."})
    if any(not isinstance(row, dict) for row in rows):
        raise ValidationError({"rows": "Each entry must be a table row."})
    prepared = []
    for row in rows:
        row = dict(row)
        for key in ('name', 'category'):
            row[key] = clean_name(row.get(key))
        if isinstance(row.get('categories'), list):
            row['categories'] = [clean_name(name) if isinstance(name, str) else name for name in row['categories']]
        labels = row.get('categories') if isinstance(row.get('categories'), list) else []
        retiring = type(row.get('item_id')) is int and row.get('is_active') is False
        if is_payroll(row['name'], row['category'], *labels) and not retiring:
            if skip_existing:
                if report is not None:
                    report.append(f"Excluded payroll entry: {row['name'] or row['category']}.")
                continue
            raise ValidationError({'rows': 'Salaries and allowances are not procurement items.'})
        prepared.append(row)
    rows = prepared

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
        ).prefetch_related('categories', 'category_record', 'availability')
    )
    by_id = {item.pk: item for item in existing_items}
    reviewer_category_names = {
        str(row.get('reviewer_category')).strip().casefold()
        for row in rows
        if isinstance(row.get('reviewer_category'), str)
        and str(row.get('reviewer_category')).strip()
        and not str(row.get('reviewer_category')).strip().isdecimal()
    }
    reviewer_category_by_name = {}
    if reviewer_category_names:
        from .models import ReviewerCategory

        reviewer_category_by_name = {
            name.casefold(): pk
            for name, pk in ReviewerCategory.objects.annotate(
                lower_name=Lower('name')
            ).filter(lower_name__in=reviewer_category_names).values_list('name', 'pk')
        }
    reviewer_category_ids = set()
    for index, row in enumerate(rows, 1):
        reviewer_category_id = row.get('reviewer_category')
        reviewer_category_label = str(row.get('reviewer_category_label') or '').strip()
        if isinstance(reviewer_category_id, str) and reviewer_category_id.strip():
            value = reviewer_category_id.strip()
            if value.isdecimal():
                reviewer_category_id = int(value)
            else:
                reviewer_category_id = reviewer_category_by_name.get(value.casefold())
                if reviewer_category_id is None:
                    reviewer_category_label = value
                else:
                    reviewer_category_label = ''
            row['reviewer_category'] = reviewer_category_id
        if 'reviewer_category' not in row and type(row.get('item_id')) is int:
            target = by_id.get(row['item_id'])
            reviewer_category_id = target.reviewer_category_id if target else None
            if target:
                reviewer_category_label = target.reviewer_category_label
        row['reviewer_category_label'] = reviewer_category_label
        if isinstance(reviewer_category_id, int) and not isinstance(reviewer_category_id, bool):
            reviewer_category_ids.add(reviewer_category_id)
    if reviewer_category_ids:
        from .models import ReviewerCategory

        valid_reviewer_category_ids = set(
            ReviewerCategory.objects.filter(pk__in=reviewer_category_ids)
            .values_list('pk', flat=True)
        )
    else:
        valid_reviewer_category_ids = set()
    pending_names, pending_codes = set(), set()
    if skip_existing:
        for batch in CatalogueSubmission.objects.filter(status='Pending').values_list('rows', flat=True):
            for entry in batch:
                if entry.get('name'):
                    pending_names.add(entry['name'].strip().casefold())
                if entry.get('code'):
                    pending_codes.add(entry['code'].strip().casefold())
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
        ).filter(lower_name__in=category_values).select_related('reviewer_category')
    }
    default_reviewer_category_ids = {
        category.reviewer_category_id for category in existing_categories.values()
        if category.reviewer_category_id
    }
    if default_reviewer_category_ids:
        from .models import ReviewerCategory
        valid_reviewer_category_ids.update(ReviewerCategory.objects.filter(
            pk__in=default_reviewer_category_ids,
            department__is_active=True,
            department__activation_pending=False,
        ).values_list('pk', flat=True))
    result, seen, seen_codes, category_types, category_names = [], set(), set(), {}, {}
    skipped = 0
    availability_cache = {}
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValidationError({"rows": f"Row {index}: expected a table row."})
        clean = {
            key: str(row.get(key, "") or "").strip()
            for key in ("category", "name", "description", "code", "type", "unit", "procurement_class")
        }
        from .units import normalize_unit
        clean['unit'] = normalize_unit(clean['unit'])
        clean['unit_price'] = parse_unit_price(row.get('unit_price'), index)
        item_id = row.get("item_id")
        if skip_existing and (
            clean['name'].casefold() in by_name
            or (clean['code'] and clean['code'].casefold() in by_code)
            or (type(item_id) is int and item_id in by_id)
            or clean['name'].casefold() in pending_names
            or (clean['code'] and clean['code'].casefold() in pending_codes)
        ):
            skipped += 1
            continue
        from .school_types import validate_school_types
        school_types = row.get('school_types')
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
            if 'unit' not in row:
                clean['unit'] = target.unit
            if 'unit_price' not in row:
                clean['unit_price'] = str(target.unit_price) if target.unit_price is not None else None
            if 'procurement_class' not in row:
                clean['procurement_class'] = target.procurement_class
            if 'classification_depends_on_use' not in row:
                clean['classification_depends_on_use'] = target.classification_depends_on_use
            if 'reviewer_category' not in row:
                clean['reviewer_category'] = target.reviewer_category_id
                clean['reviewer_category_label'] = target.reviewer_category_label
        mapped_category = existing_categories.get(clean['category'].casefold())
        if (
            not clean.get('reviewer_category')
            and not clean.get('reviewer_category_label')
            and mapped_category
            and mapped_category.reviewer_category_id
        ):
            clean['reviewer_category'] = mapped_category.reviewer_category_id
        depends_on_use = row.get(
            'classification_depends_on_use',
            clean.get('classification_depends_on_use', False),
        )
        if not isinstance(depends_on_use, bool):
            raise ValidationError({"rows": f"Row {index}: invalid use-dependent classification flag."})
        clean['classification_depends_on_use'] = depends_on_use
        reviewer_category_id = row.get('reviewer_category', clean.get('reviewer_category'))
        reviewer_category_label = str(row.get('reviewer_category_label') or '').strip()
        if len(reviewer_category_label) > 100:
            raise ValidationError({"rows": f"Row {index}: reviewer category label exceeds 100 characters."})
        if reviewer_category_id in (None, ''):
            clean['reviewer_category'] = None
            clean['reviewer_category_label'] = reviewer_category_label
        elif (not isinstance(reviewer_category_id, int) or isinstance(reviewer_category_id, bool)
              or reviewer_category_id not in valid_reviewer_category_ids):
            raise ValidationError({"rows": f"Row {index}: choose a valid reviewer category."})
        else:
            clean['reviewer_category'] = reviewer_category_id
            clean['reviewer_category_label'] = ''
        if clean['procurement_class'] not in {'', *[choice for choice, _ in CatalogueItem.ProcurementClass.choices]}:
            raise ValidationError({"rows": f"Row {index}: choose a valid procurement classification."})
        if clean['classification_depends_on_use']:
            clean['procurement_class'] = ''
        from .availability import availability_data, validate_availability, availability_from_columns
        scope_key = json.dumps([row.get('availability'), row.get('school'), row.get('department')], sort_keys=True)
        if scope_key not in availability_cache:
            supplied = row.get('availability') if 'availability' in row else availability_from_columns(row)
            availability_cache[scope_key] = validate_availability(supplied) if supplied is not None else None
        if availability_cache[scope_key] is not None:
            clean['availability'] = availability_cache[scope_key]
        elif target:
            clean['availability'] = availability_data(target)
        clean['school_types'] = validate_school_types(school_types if school_types is not None else target.school_types if target else [])
        clean["type"] = {"": "goods", "good": "goods", "service": "services"}.get(
            clean["type"].lower(), clean["type"].lower()
        )
        if clean['name'] and not clean['unit']:
            raise ValidationError({'rows': f'Row {index}: provide a unit of measure for the item.'})
        if require_routing and clean['name'] and not clean['procurement_class'] and not clean['classification_depends_on_use']:
            raise ValidationError({'rows': f'Row {index}: choose a procurement classification or mark it as use-dependent.'})
        if (
            not clean["category"]
            or len(clean["category"]) > 100
            or len(clean["name"]) > 200
            or len(clean["code"]) > 100
            or len(clean["description"]) > 10000
            or len(clean['unit']) > 50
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
            if previous.get('unit') and clean['unit'] and previous['unit'] != clean['unit']:
                raise ValidationError({'rows': f"Row {index}: this item has different units. Review its packaging."})
            previous['unit'] = previous.get('unit') or clean['unit']
            from .school_types import merge_school_types
            previous['school_types'] = merge_school_types(previous['school_types'], clean['school_types'])
            if previous.get('availability') and clean.get('availability'):
                previous['availability'] = list({(entry['school'], entry.get('department')): entry
                    for entry in previous['availability'] + clean['availability']}.values())
            elif 'availability' in previous or 'availability' in clean:
                previous['availability'] = []
            if previous['type'] != clean['type'] or (previous['code'] and clean['code'] and previous['code'].casefold() != clean['code'].casefold()):
                raise ValidationError({'rows': f'Row {index}: repeated item has a different type or code.'})
            if (previous.get('procurement_class') != clean.get('procurement_class')
                    or previous.get('classification_depends_on_use') != clean.get('classification_depends_on_use')
                    or previous.get('reviewer_category') != clean.get('reviewer_category')
                    or previous.get('reviewer_category_label') != clean.get('reviewer_category_label')):
                raise ValidationError({'rows': f'Row {index}: repeated item has conflicting routing configuration.'})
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
    if skipped and report is not None:
        message = f'Skipped {skipped} existing item(s). Existing items were left unchanged.'
        if message not in report:
            report.append(message)
    if report is not None:
        unmapped_count = sum(bool(row.get('reviewer_category_label')) for row in result)
        if unmapped_count:
            message = f'{unmapped_count} item(s) have reviewer category labels that are not configured yet. They can be mapped later.'
            if message not in report:
                report.append(message)
    return result


@transaction.atomic
def submit_catalogue_suggestion(request, category, items, revision_of=None):
    """Save a requester proposal without publishing it or treating it as a requisition."""
    from approvals.routing import covered_reviewers

    user = request.user
    if not user.is_authenticated or not user.is_active:
        raise PermissionDenied("An active staff account is required to suggest catalogue items.")
    category = str(category or "").strip()
    if not category or len(category) > 100:
        raise ValidationError({"category": "Enter a category name up to 100 characters."})
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValidationError({"items": "Add between 1 and 100 items to this suggestion."})
    if any(not isinstance(item, dict) for item in items):
        raise ValidationError({"items": "Each suggested item must be an item record."})
    if any(
        not str(item.get("name", "")).strip()
        or not str(item.get("unit", "")).strip()
        for item in items
    ):
        raise ValidationError({"items": "Every suggested item needs a name and unit of measure."})

    item_types = {
        {"good": "goods", "service": "services"}.get(
            str(item.get("type", "goods")).strip().lower(),
            str(item.get("type", "goods")).strip().lower(),
        )
        for item in items
    }
    if len(item_types) != 1 or not item_types.issubset({"goods", "services"}):
        raise ValidationError({"items": "Items in one category must all be Goods or all be Services."})

    rows = [{
        "category": category,
        "name": item.get("name", ""),
        "description": item.get("description", ""),
        "unit": item.get("unit", ""),
        "type": item.get("type", "goods"),
        "procurement_class": "",
        "classification_depends_on_use": False,
        "reviewer_category": None,
        "school_types": [],
    } for item in items]
    names = [str(row["name"] or "").strip().casefold() for row in rows]
    if len(names) != len(set(names)):
        raise ValidationError({"items": "Remove duplicate item names from this suggestion."})
    pending_names = {
        str(row.get("name", "")).strip().casefold()
        for batch in CatalogueSubmission.objects.filter(status="Pending").values_list("rows", flat=True)
        for row in batch
        if row.get("name")
    }
    if any(name in pending_names for name in names):
        raise ValidationError({"items": "An item with that name is already awaiting Finance review."})
    normalized = normalize_rows(rows, require_routing=False)

    finance_reviewers = finance_reviewer_list(user.pk)
    if not finance_reviewers:
        raise ValidationError({
            "detail": "No independent Finance reviewer is assigned to catalogue submissions yet.",
        })

    if revision_of is not None:
        revision_of = CatalogueSubmission.objects.select_for_update().get(pk=revision_of.pk)
        if (
            revision_of.submission_type != CatalogueSubmission.SubmissionType.REQUESTER_SUGGESTION
            or revision_of.status != "Returned"
            or revision_of.submitted_by_id != user.pk
        ):
            raise PermissionDenied("Only the original requester can revise a returned suggestion.")
        if revision_of.revisions.filter(status="Pending").exists():
            raise ValidationError({"detail": "A revision is already awaiting Finance review."})

    submission = CatalogueSubmission.objects.create(
        submitted_by=user,
        rows=normalized,
        source_name=f"Suggestion: {category}"[:255],
        revision_of=revision_of,
        submission_type=CatalogueSubmission.SubmissionType.REQUESTER_SUGGESTION,
    )
    generated = iter(reserve_record_codes(
        "item", sum(bool(row["name"]) for row in normalized), for_proposal=True,
    ))
    for row in normalized:
        if row["name"] and not row["code"]:
            row["code"] = next(generated)
    submission.rows = normalized
    submission.save(update_fields=["rows"])

    from notifications.services import notify_user
    from notifications.models import NotificationEvent
    for reviewer in finance_reviewers:
        notify_user(
            reviewer,
            event=NotificationEvent.APPROVAL_REQUEST,
            title="Catalogue suggestion awaiting Finance",
            message=f"{user.get_full_name() or user.get_username()} suggested {len(normalized)} items for {category}.",
            related=submission,
        )
    from audit.services import record_audit
    record_audit(
        action="create",
        module="catalogue",
        request=request,
        instance=submission,
        details=f"Requester suggested {len(normalized)} catalogue items for {category}.",
    )
    return submission


@transaction.atomic
def submit_catalogue(request, rows, upload=None, revision_of=None):
    user = request.user
    if (
        not acts_as_admin(user)
    ):
        raise PermissionDenied(
            "Only an active system administrator can submit catalogue changes."
        )
    from approvals.routing import covered_reviewers
    reviewers = finance_reviewer_list(user.pk)
    if not reviewers:
        raise ValidationError(
            {
                "detail": "Assign an active Finance reviewer other than yourself before sending this catalogue."
            }
        )
    normalized = normalize_rows(rows, skip_existing=skip_saved_items(upload), report=getattr(upload, 'catalogue_import_report', None), require_routing=True)
    if not normalized:
        return None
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
    normalized = normalize_rows(normalized, skip_existing=skip_saved_items(upload), report=getattr(upload, 'catalogue_import_report', None), require_routing=True)
    if not normalized:
        return None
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
    ).prefetch_related('categories', 'availability')}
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
            from .availability import availability_data
            row['baseline_availability'] = availability_data(locked_items[row['item_id']])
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
def review_catalogue(request, pk, decision, note, submitted_rows=None):
    submission = CatalogueSubmission.objects.select_for_update().get(pk=pk)
    if request.user.pk not in [actor.pk for _, actor, _ in catalogue_cover(submission)]:
        raise PermissionDenied(
            "An independent Finance user must review this catalogue."
        )
    if submission.status != "Pending":
        raise ValidationError({"detail": "This catalogue has already been reviewed."})
    if submitted_rows is not None:
        if submission.submission_type != CatalogueSubmission.SubmissionType.REQUESTER_SUGGESTION:
            raise ValidationError({"rows": "Only requester suggestions can be routed during Finance review."})
        if not isinstance(submitted_rows, list) or len(submitted_rows) != len(submission.rows):
            raise ValidationError({"rows": "Keep every suggested item in the Finance review."})
        editable_routing = (
            "procurement_class", "classification_depends_on_use", "reviewer_category",
            "reviewer_category_label",
        )
        merged_rows = []
        for index, (original, supplied) in enumerate(zip(submission.rows, submitted_rows), 1):
            if not isinstance(supplied, dict) or any(
                supplied.get(key) != original.get(key)
                for key in ("category", "name", "description", "unit", "type", "code")
            ):
                raise ValidationError({"rows": f"Item {index} details cannot be changed during routing."})
            merged_rows.append({
                **original,
                **{key: supplied[key] for key in editable_routing if key in supplied},
            })
        submission.rows = normalize_rows(merged_rows, require_routing=False)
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
                from .availability import availability_data
                if (current is None or snapshot(current) != row.get("baseline")
                    or ('baseline_availability' in row and current is not None and availability_data(current) != row['baseline_availability'])
                    or ('baseline_categories' in row and sorted(entry.pk for entry in current.categories.all()) != row['baseline_categories'])):
                    raise ValidationError(
                        {
                            "detail": "A saved item changed after this submission. Reject it and submit the updated catalogue again."
                        }
                    )
        rows = normalize_rows(
            submission.rows,
            require_routing=(submission.submission_type == CatalogueSubmission.SubmissionType.REQUESTER_SUGGESTION),
        )
        if submission.submission_type == CatalogueSubmission.SubmissionType.REQUESTER_SUGGESTION:
            reviewer_category_ids = {row.get("reviewer_category") for row in rows}
            if None in reviewer_category_ids or len(reviewer_category_ids) != 1:
                raise ValidationError({"rows": "Assign one reviewer category to the suggested category before approval."})
            if any(not row.get("procurement_class") and not row.get("classification_depends_on_use") for row in rows):
                raise ValidationError({"rows": "Classify every item before approval."})
            from .models import ReviewerCategory
            active_reviewer_categories = set(ReviewerCategory.objects.filter(
                pk__in=[row["reviewer_category"] for row in rows],
                department__is_active=True,
                department__activation_pending=False,
            ).values_list("pk", flat=True))
            if any(row["reviewer_category"] not in active_reviewer_categories for row in rows):
                raise ValidationError({"rows": "Choose an active reviewer category for every item."})
            submission.rows = rows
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
                    new_categories[key] = CatalogueCategory(name=name, type=row['type'], school_types=row['school_types'])
                elif key in new_categories:
                    from .school_types import merge_school_types
                    new_categories[key].school_types = merge_school_types(new_categories[key].school_types, row['school_types'])
                if key in new_categories and not row['name']:
                    new_categories[key].description = row['description']
        codes = reserve_record_codes("category", len(new_categories))
        for category, code in zip(new_categories.values(), codes):
            category.code = code
        CatalogueCategory.objects.bulk_create(
            list(new_categories.values()), batch_size=500
        )
        categories.update(new_categories)
        from .models import CategoryAvailability
        category_assignments = []
        for row in rows:
            if not row['name'] and row.get('availability'):
                category = new_categories.get(row['category'].casefold())
                if category is None:
                    raise ValidationError({'rows': 'Use Edit category to change existing category availability.'})
                category_assignments.extend(CategoryAvailability(category=category,
                    school_id=scope['school'], department_id=scope.get('department'))
                    for scope in row['availability'])
        CategoryAvailability.objects.bulk_create(category_assignments, batch_size=500)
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
                    unit=row['unit'],
                    unit_price=row.get('unit_price') or None,
                    school_types=row['school_types'],
                    code=row["code"],
                    type=row["type"],
                    category=category.name,
                    category_record=category,
                    review_status="Approved",
                    is_active=row.get("is_active", True),
                    procurement_class=row.get('procurement_class', ''),
                    classification_depends_on_use=row.get('classification_depends_on_use', False),
                    reviewer_category_id=row.get('reviewer_category'),
                    reviewer_category_label=row.get('reviewer_category_label', ''),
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
                    "unit",
                    "unit_price",
                    "school_types",
                    "code",
                    "type",
                    "category",
                    "category_record",
                    "review_status",
                    "is_active",
                    "procurement_class",
                    "classification_depends_on_use",
                    "reviewer_category",
                    "reviewer_category_label",
                    "updated_at",
                ],
                batch_size=500,
            )
        through = CatalogueItem.categories.through
        from .models import ItemAvailability
        ItemAvailability.objects.filter(item_id__in=[item.pk for item in edited_items]).delete()
        ItemAvailability.objects.bulk_create([
            ItemAvailability(item=item, school_id=scope['school'], department_id=scope.get('department'))
            for (item, _), row in zip(memberships, [row for row in rows if row['name']])
            for scope in row.get('availability', [])
        ], batch_size=500)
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
        update_fields=["status", "reviewed_by", "review_note", "reviewed_at", "rows"]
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
