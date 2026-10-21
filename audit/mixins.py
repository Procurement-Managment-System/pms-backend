from .models import AuditLog
from .services import diff, record_audit, snapshot


class AuditedViewSetMixin:
    """Automatically write audit records for create/update/delete actions.

    Set ``audit_module`` on the viewset. Optionally set ``audit_notify=True``
    to broadcast an in-app notification to administrators after a change.
    """

    audit_module = ""
    audit_notify = False

    def audit_save_kwargs(self):
        """Extra kwargs passed to ``serializer.save()`` (e.g. updated_by)."""

        return {}

    def _notify(self, instance, verb):
        # Imported lazily to avoid a circular import between audit and
        # notifications at module load time.
        from notifications.services import notify_staff

        notify_staff(
            event="procurement_config_changed",
            title="Procurement configuration updated",
            message=f"{instance._meta.verbose_name.title()} "
            f"'{instance}' was {verb}.",
            related=instance,
        )

    def perform_create(self, serializer):
        instance = serializer.save(**self.audit_save_kwargs())
        record_audit(
            action=AuditLog.Action.CREATE,
            module=self.audit_module,
            request=self.request,
            instance=instance,
            details=f"Created {instance._meta.verbose_name}.",
        )
        if self.audit_notify:
            self._notify(instance, "created")
        return instance

    def perform_update(self, serializer):
        before = snapshot(serializer.instance)
        instance = serializer.save(**self.audit_save_kwargs())
        after = snapshot(instance)
        record_audit(
            action=AuditLog.Action.UPDATE,
            module=self.audit_module,
            request=self.request,
            instance=instance,
            details=f"Updated {instance._meta.verbose_name}.",
            changes=diff(before, after),
        )
        if self.audit_notify:
            self._notify(instance, "updated")
        return instance

    def perform_destroy(self, instance):
        record_audit(
            action=AuditLog.Action.DELETE,
            module=self.audit_module,
            request=self.request,
            instance=instance,
            details=f"Deleted {instance._meta.verbose_name}.",
            changes=snapshot(instance),
        )
        if self.audit_notify:
            self._notify(instance, "deleted")
        instance.delete()
