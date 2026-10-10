from datetime import date, datetime
from decimal import Decimal

from .models import AuditLog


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
    ip_address = None
    user_agent = ""
    if request is not None:
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            actor = user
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
