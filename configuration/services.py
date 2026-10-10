from django.apps import apps

from approvals.models import ApprovalLevel, ApprovalRule, Delegation

from .models import (
    EscalationRule,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
)


def get_setting(key, default=None, cast=True):
    """Return the value of a system setting (or ``default`` if missing)."""

    setting = SystemSetting.objects.filter(key=key).first()
    if setting is None:
        return default
    return setting.cast_value() if cast else setting.value


def configuration_overview():
    """Aggregate configured procurement configuration for the admin view."""

    settings_by_group = {}
    for setting in SystemSetting.objects.all():
        settings_by_group.setdefault(setting.group, []).append(setting)

    return {
        "settings": {
            group: [
                {
                    "key": s.key,
                    "label": s.label,
                    "value": "********" if s.is_secret else s.value,
                    "value_type": s.value_type,
                    "is_editable": s.is_editable,
                    "is_secret": s.is_secret,
                }
                for s in items
            ]
            for group, items in settings_by_group.items()
        },
        "counts": {
            "settings": SystemSetting.objects.count(),
            "procurement_rules": ProcurementRule.objects.count(),
            "approval_levels": ApprovalLevel.objects.count(),
            "approval_rules": ApprovalRule.objects.count(),
            "workflow_routes": WorkflowRoute.objects.count(),
            "escalation_rules": EscalationRule.objects.count(),
            "active_delegations": Delegation.objects.filter(is_active=True).count(),
        },
    }
