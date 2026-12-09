
from datetime import date, datetime
from decimal import Decimal

from .models import AuditLog


ROLE_KEYS = (
    "admin",
    "cfo",
    "board",
    "finance",
    "procurement",
    "contract_officer",
    "store_manager",
    "budget_holder",
    "department_head",
    "auditor",
    "requester",
)

# ``system`` and ``unknown`` are accepted by the role filter even though they
# are not groups: rows written without an actor, and old rows with no role.
ROLE_FILTER_KEYS = frozenset(ROLE_KEYS) | {"system", "unknown"}


def primary_role(user):
    """Return the first matching role key for ``user``.

    The order is deliberate: a user with several roles is described by the
    most privileged one. ``None`` means the event had no actor.
    """

    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return "system"

    from core.permissions import (
        FINANCE_ROLE_PATTERN,
        PROCUREMENT_ROLE_PATTERN,
        is_admin,
        is_auditor,
        is_board_member,
        is_cfo,
        is_contract_officer,
        is_department_head,
    )

    if is_admin(user):
        return "admin"
    if is_cfo(user):
        return "cfo"
    if is_board_member(user):
        return "board"
    if user.groups.filter(name__iregex=FINANCE_ROLE_PATTERN).exists():
        return "finance"
    if user.groups.filter(name__iregex=PROCUREMENT_ROLE_PATTERN).exists():
        return "procurement"
    if is_contract_officer(user):
        return "contract_officer"
    if user.groups.filter(name__iexact="Store Manager").exists():
        return "store_manager"
    from requisitions.services import is_budget_holder

    if is_budget_holder(user):
        return "budget_holder"
    if is_department_head(user):
        return "department_head"
    if is_auditor(user):
        return "auditor"
    return "requester"


def eligible_issue_owners():
    from django.contrib.auth import get_user_model

    from core.permissions import AUDITOR_ROLE_PATTERN
    from suppliers.models import SupplierAccount

    return (
        get_user_model().objects.filter(is_active=True)
        .exclude(groups__name__iexact="Supplier")
        .exclude(groups__name__iexact="Store Manager")
        .exclude(groups__name__iregex=AUDITOR_ROLE_PATTERN)
        .exclude(pk__in=SupplierAccount.objects.values("user_id"))
    )


def actor_roles_snapshot(user):
    if user is None or not getattr(user, "is_authenticated", False):
        return []
    return sorted(user.groups.values_list("name", flat=True))


def snapshot(instance):
    """Return a JSON-safe dict of an instance's concrete field values."""

    if instance is None:
        return {}

    data = {}
    for field in instance._meta.concrete_fields:
        if field.name in {"created_at", "updated_at"}:
            continue
        value = getattr(instance, field.attname)
        if isinstance(value, (str, int, float, bool)) or value is None:
            data[field.name] = value
        elif isinstance(value, Decimal):
            data[field.name] = str(value)
        elif isinstance(value, (datetime, date)):
            data[field.name] = value.isoformat()
        else:
            data[field.name] = str(value)
    return data


def diff(before, after):
    """Return a ``{field: {from, to}}`` mapping of changed values."""

    changes = {}
    for key, new_value in after.items():
        old_value = before.get(key)
        if old_value != new_value:
            changes[key] = {"from": old_value, "to": new_value}
    return changes


def _client_ip(request):
    if request is None:
        return None
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def record_audit(
    *,
    action,
    module,
    request=None,
    instance=None,
    details="",
    changes=None,
    status="success",
):
    """Create an :class:`AuditLog` entry and return it."""

    actor = None
    actor_name_snapshot = ""
    ip_address = None
    user_agent = ""

    if request is not None:
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            actor = user
            actor_name_snapshot = user.get_username()

        ip_address = _client_ip(request)
        user_agent = request.META.get("HTTP_USER_AGENT", "")[:255]

    object_type = ""
    object_id = ""
    object_repr = ""

    if instance is not None:
        object_type = instance._meta.label
        object_id = str(instance.pk)
        object_repr = str(instance)[:255]

    return AuditLog.objects.create(
        actor=actor,
        actor_name_snapshot=actor_name_snapshot,
        actor_role=primary_role(actor),
        actor_roles=actor_roles_snapshot(actor),
        action=action,
        module=module,
        object_type=object_type,
        object_id=object_id,
        object_repr=object_repr,
        details=details,
        changes=changes or {},
        status=status,
        ip_address=ip_address,
        user_agent=user_agent,
    )


def notify_config_change(instance, verb):
    # Imported lazily to avoid a circular import between audit and notifications.
    from notifications.services import notify_staff

    notify_staff(
        event="procurement_config_changed",
        title="Procurement configuration updated",
        message=f"{instance._meta.verbose_name.title()} '{instance}' was {verb}.",
        related=instance,
    )


def audited_create(serializer, request, module, notify=False, **save_kwargs):
    instance = serializer.save(**save_kwargs)
    record_audit(
        action=AuditLog.Action.CREATE,
        module=module,
        request=request,
        instance=instance,
        details=f"Created {instance._meta.verbose_name}.",
    )
    if notify:
        notify_config_change(instance, "created")
    return instance


def audited_update(serializer, request, module, notify=False, **save_kwargs):
    before = snapshot(serializer.instance)
    is_user = serializer.instance._meta.label_lower == "users.user"
    if is_user:
        before["roles"] = actor_roles_snapshot(serializer.instance)
    instance = serializer.save(**save_kwargs)
    after = snapshot(instance)
    if is_user:
        after["roles"] = actor_roles_snapshot(instance)
    record_audit(
        action=AuditLog.Action.UPDATE,
        module=module,
        request=request,
        instance=instance,
        details=f"Updated {instance._meta.verbose_name}.",
        changes=diff(before, after),
    )
    if notify:
        notify_config_change(instance, "updated")
    return instance


def audited_delete(instance, request, module, notify=False):
    record_audit(
        action=AuditLog.Action.DELETE,
        module=module,
        request=request,
        instance=instance,
        details=f"Deleted {instance._meta.verbose_name}.",
        changes=snapshot(instance),
    )
    if notify:
        notify_config_change(instance, "deleted")
    instance.delete()
