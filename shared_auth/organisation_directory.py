"""Mirror GreenHill Auth's campus, school, department and shop directory into PMS.

Auth owns organisation identities. PMS keeps local primary keys and business
settings, linking records to Auth through stable source IDs. The sync is
additive and idempotent; it never deletes PMS records or guesses through an
ambiguous school-name match.
"""

import logging
import hashlib
import json

from django.conf import settings
from django.core.cache import cache

from django.db import transaction

from core.record_codes import reserve_record_code
from departments.models import (
    AuthDepartmentLink,
    Department,
    PhysicalCampus,
    School,
    Shop,
)

logger = logging.getLogger(__name__)

SCHOOL_TYPES = {"nursery", "primary", "secondary", "international"}
MAX_LOCAL_NAME_LENGTH = 150
MAX_SHOP_NAME_LENGTH = 120


def _key(value):
    return value.strip().casefold() if isinstance(value, str) else ""


def _source_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _directory_rows(claims):
    directory = claims.get("organization_directory")
    if not isinstance(directory, dict):
        return None
    rows = {name: directory.get(name) for name in ("campuses", "schools", "departments")}
    if not all(isinstance(value, list) for value in rows.values()):
        logger.warning("Ignoring incomplete Auth organization directory claim")
        return None
    # Shops were added to the claim later; an older Auth sends no list.
    shops = directory.get("shops")
    if shops is not None and not isinstance(shops, list):
        logger.warning("Ignoring malformed shop list in Auth organization directory")
        shops = None
    rows["shops"] = shops or []
    return rows


def _valid_name(value):
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value.strip()) <= MAX_LOCAL_NAME_LENGTH
    )


def _by_source_id(model, source_id):
    return model.objects.select_for_update().filter(auth_id=source_id).first()


def _named_matches(model, name):
    wanted = _key(name)
    candidates = model.objects.select_for_update().filter(name__iexact=name)
    return [item for item in candidates if _key(item.name) == wanted]


def _rename_if_available(instance, name, model):
    if instance.name == name:
        return True
    if any(item.pk != instance.pk for item in _named_matches(model, name)):
        logger.warning(
            "Cannot rename Auth-linked %s %s to %r; that name is already used",
            model.__name__, instance.pk, name,
        )
        return False
    instance.name = name
    return True


def _sync_campus(row):
    source_id = row.get("id")
    raw_name = row.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    is_active = row.get("is_active")
    if (
        not _source_id(source_id)
        or not _valid_name(name)
        or len(name) > 100
        or not isinstance(is_active, bool)
    ):
        logger.warning("Skipping malformed campus in Auth organization directory")
        return None

    campus = _by_source_id(PhysicalCampus, source_id)
    if not is_active and campus is None:
        return None
    if campus is None:
        matches = _named_matches(PhysicalCampus, name)
        if len(matches) > 1:
            logger.warning("Skipping ambiguous Auth campus name %r", name)
            return None
        campus = matches[0] if matches else None
        if campus and campus.auth_id not in (None, source_id):
            logger.warning("Skipping campus %r: it is linked to a different Auth ID", name)
            return None

    if campus is None:
        campus = PhysicalCampus.objects.create(name=name, auth_id=source_id)
        return campus

    if campus.auth_id not in (None, source_id):
        logger.warning("Skipping campus %r: it is linked to a different Auth ID", name)
        return None
    if not _rename_if_available(campus, name, PhysicalCampus):
        return None
    campus.auth_id = source_id
    campus.save(update_fields=["name", "auth_id"])
    return campus


def _sync_school(row, campuses):
    source_id = row.get("id")
    campus_id = row.get("campus_id")
    raw_name = row.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    school_type = row.get("school_type", "")
    is_active = row.get("is_active")
    campus = campuses.get(campus_id) if _source_id(campus_id) else None
    if (
        not _source_id(source_id)
        or campus is None
        or not _valid_name(name)
        or not isinstance(school_type, str)
        or school_type not in SCHOOL_TYPES
        or not isinstance(is_active, bool)
    ):
        logger.warning("Skipping malformed or unmapped Auth school %r", name)
        return None

    school = _by_source_id(School, source_id)
    if not is_active and school is None:
        return None
    if school is None:
        matches = _named_matches(School, name)
        if len(matches) > 1:
            logger.warning("Skipping ambiguous Auth school name %r", name)
            return None
        school = matches[0] if matches else None
        if school and school.auth_id not in (None, source_id):
            logger.warning("Skipping school %r: it is linked to a different Auth ID", name)
            return None

    if school is None:
        return School.objects.create(
            auth_id=source_id,
            name=name,
            physical_campus=campus,
            school_type=school_type,
            is_active=is_active,
            code=reserve_record_code("school"),
        )

    if school.auth_id not in (None, source_id):
        logger.warning("Skipping school %r: it is linked to a different Auth ID", name)
        return None
    if school.physical_campus_id not in (None, campus.pk):
        logger.warning(
            "Skipping Auth school %r: PMS already places it on a different campus",
            name,
        )
        return None
    if not _rename_if_available(school, name, School):
        return None

    school.auth_id = source_id
    school.physical_campus = campus
    school.school_type = school_type
    school.is_active = is_active
    school.save(update_fields=[
        "auth_id", "name", "physical_campus", "school_type", "is_active",
    ])
    return school


def _department_for_name(name):
    matches = _named_matches(Department, name)
    if len(matches) > 1:
        logger.warning("Skipping ambiguous Auth department name %r", name)
        return None
    if matches:
        return matches[0]
    return Department.objects.create(
        name=name,
        code=reserve_record_code("department"),
    )


def _sync_department(row, schools):
    source_id = row.get("id")
    school_id = row.get("school_id")
    raw_name = row.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    is_active = row.get("is_active")
    school = schools.get(school_id) if _source_id(school_id) else None
    if (
        not _source_id(source_id)
        or school is None
        or not _valid_name(name)
        or not isinstance(is_active, bool)
    ):
        logger.warning("Skipping malformed or unmapped Auth department %r", name)
        return

    link = AuthDepartmentLink.objects.select_for_update().select_related(
        "department", "school",
    ).filter(auth_id=source_id).first()
    if not is_active and link is None:
        return
    if link:
        department = link.department
        other_names = AuthDepartmentLink.objects.filter(
            department=department,
        ).exclude(auth_id=source_id).exclude(auth_name__iexact=name).exists()
        if not other_names:
            _rename_if_available(department, name, Department)
        link.auth_name = name
        link.school = school
        link.is_active = is_active
        link.save(update_fields=["auth_name", "school", "is_active", "updated_at"])
    else:
        department = _department_for_name(name)
        if department is None:
            return
        link = AuthDepartmentLink.objects.create(
            auth_id=source_id,
            auth_name=name,
            school=school,
            department=department,
            is_active=is_active,
        )

    # Migrate the legacy single-school label into the relation before adding
    # new links; otherwise an existing school association could disappear from
    # consumers that now prefer the many-school relation.
    if department.campus:
        legacy_schools = _named_matches(School, department.campus)
        if len(legacy_schools) == 1:
            department.campuses.add(legacy_schools[0])

    # PMS departments can serve more than one school. Keep existing links and
    # add the Auth-managed school without replacing local department settings.
    department.campuses.add(school)
    if not department.campus:
        department.campus = school.name
        department.save(update_fields=["campus"])


def _sync_shop(row):
    """Link one Auth shop to a PMS shop by Auth ID, then code, then exact name.

    PMS has no retired state for shops, so a retired Auth shop is never
    created here; one that is already linked keeps its link and name.
    """
    source_id = row.get("id")
    code = row.get("code")
    raw_name = row.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    is_active = row.get("is_active")
    if (
        not _source_id(source_id)
        or not isinstance(code, str)
        or not code.strip()
        or len(code.strip()) > 40
        or not _valid_name(name)
        or len(name) > MAX_SHOP_NAME_LENGTH
        or not isinstance(is_active, bool)
    ):
        logger.warning("Skipping malformed shop in Auth organization directory")
        return None
    code = code.strip()

    shop = _by_source_id(Shop, source_id)
    if shop is None:
        shop = Shop.objects.select_for_update().filter(auth_code=code).first()
        if shop is not None and shop.auth_id not in (None, source_id):
            logger.warning("Skipping Auth shop %r: its code is linked to a different Auth ID", code)
            return None
    if shop is None:
        if not is_active:
            return None
        matches = _named_matches(Shop, name)
        if len(matches) > 1:
            logger.warning("Skipping ambiguous Auth shop name %r", name)
            return None
        shop = matches[0] if matches else None
        if shop and (shop.auth_id is not None or shop.auth_code is not None):
            logger.warning("Skipping shop %r: it is linked to a different Auth shop", name)
            return None

    if shop is None:
        return Shop.objects.create(name=name, auth_id=source_id, auth_code=code)

    if shop.auth_code not in (None, code) and shop.auth_id == source_id:
        # Auth's code never changes; a different one means a rebuilt Auth
        # database or a mistaken link. Keep the existing link untouched.
        logger.warning("Skipping Auth shop %r: PMS has it under code %r", code, shop.auth_code)
        return None
    if is_active:
        _rename_if_available(shop, name, Shop)
    shop.auth_id = source_id
    shop.auth_code = code
    shop.save(update_fields=["name", "auth_id", "auth_code"])
    return shop


@transaction.atomic
def _apply_directory(rows):
    campuses = {}
    for row in rows["campuses"]:
        if not isinstance(row, dict):
            logger.warning("Skipping malformed campus row in Auth organization directory")
            continue
        campus = _sync_campus(row)
        if campus is not None:
            campuses[row["id"]] = campus

    schools = {}
    for row in rows["schools"]:
        if not isinstance(row, dict):
            logger.warning("Skipping malformed school row in Auth organization directory")
            continue
        school = _sync_school(row, campuses)
        if school is not None:
            schools[row["id"]] = school

    for row in rows["departments"]:
        if not isinstance(row, dict):
            logger.warning("Skipping malformed department row in Auth organization directory")
            continue
        _sync_department(row, schools)

    for row in rows["shops"]:
        if not isinstance(row, dict):
            logger.warning("Skipping malformed shop row in Auth organization directory")
            continue
        _sync_shop(row)
    return True


def sync_auth_organisation_directory(claims):
    """Mirror the PMS-scoped Auth directory, tolerating older Auth releases.

    A missing claim means Auth has not deployed the directory contract yet.
    In that case PMS keeps its existing structures and sign-in behavior.
    """
    if not isinstance(claims, dict):
        return False
    rows = _directory_rows(claims)
    if rows is None:
        return False
    try:
        return _apply_directory(rows)
    except Exception:
        # Directory sync is additive metadata. A mapping conflict must not
        # prevent an otherwise valid user from signing in to PMS.
        logger.exception("Could not sync GreenHill Auth's PMS organization directory")
        return False


# The directory is the same organization metadata for every PMS-scoped
# identity. Reapplying an identical verified snapshot during parallel session
# refreshes creates avoidable database writes and locks. A changed snapshot is
# always processed immediately; an unsuccessful sync is never cached.
DIRECTORY_SYNC_TTL = 60


def sync_auth_organisation_directory_if_changed(claims):
    rows = _directory_rows(claims) if isinstance(claims, dict) else None
    if rows is None:
        return False
    fingerprint = hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    issuer_key = hashlib.sha256(settings.OIDC_ISSUER.encode()).hexdigest()
    key = f"greenhill:directory-sync:v1:{issuer_key}"
    try:
        if cache.get(key) == fingerprint:
            return True
    except Exception:
        logger.debug("Auth directory cache unavailable; syncing normally")
    success = sync_auth_organisation_directory(claims)
    if success:
        try:
            cache.set(key, fingerprint, DIRECTORY_SYNC_TTL)
        except Exception:
            logger.debug("Could not cache Auth directory synchronization")
    return success
