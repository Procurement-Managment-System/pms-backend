from django.conf import settings
from django.db import models


# Modules a Procurement Officer is authorized to review in the audit trail.
PROCUREMENT_MODULES = {"requisitions", "suppliers", "deliveries", "reports"}


class AuditLogImmutableError(Exception):
    """Audit rows are append-only inside the application."""


IMMUTABLE_MESSAGE = (
    "Audit log entries cannot be changed or deleted through the application. "
    "Old entries may only be removed by a deliberate database maintenance procedure."
)


class AuditLogQuerySet(models.QuerySet):
    """The default queryset refuses bulk changes and deletes.

    Deleting a user still sets ``actor`` to NULL: Django's delete collector
    applies SET_NULL through the plain base manager, not this queryset.
    """

    def update(self, **kwargs):
        raise AuditLogImmutableError(IMMUTABLE_MESSAGE)

    def delete(self):
        raise AuditLogImmutableError(IMMUTABLE_MESSAGE)


class AuditLog(models.Model):
    """Immutable record of an action performed in the system."""

    objects = AuditLogQuerySet.as_manager()

    class Action(models.TextChoices):
        CREATE = "create", "Create"
        UPDATE = "update", "Update"
        DELETE = "delete", "Delete"
        VIEW = "view", "View"
        APPROVE = "approve", "Approve"
        REJECT = "reject", "Reject"
        RETURN = "return", "Return"
        LOGIN = "login", "Login"
        LOGOUT = "logout", "Logout"
        CONFIGURE = "configure", "Configure"
        OTHER = "other", "Other"

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
    )
    actor_name_snapshot = models.CharField(max_length=150, blank=True)
    action = models.CharField(
        max_length=32, choices=Action.choices, default=Action.OTHER
    )
    module = models.CharField(max_length=100)
    object_type = models.CharField(max_length=100, blank=True)
    object_id = models.CharField(max_length=64, blank=True)
    object_repr = models.CharField(max_length=255, blank=True)
    details = models.TextField(blank=True)
    changes = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=32, default="success")
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["module"]),
            models.Index(fields=["object_type", "object_id"]),
            models.Index(fields=["created_at"]),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AuditLogImmutableError(IMMUTABLE_MESSAGE)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AuditLogImmutableError(IMMUTABLE_MESSAGE)

    def __str__(self):
        target = self.object_repr or self.object_type
        return f"[{self.module}] {self.action} {target}".strip()
