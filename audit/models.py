from django.conf import settings
from django.db import models


# Modules a Procurement Officer is authorized to review in the audit trail.
PROCUREMENT_MODULES = {"requisitions", "suppliers", "deliveries", "reports"}


class AuditLog(models.Model):
    """Immutable record of an action performed in the system."""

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

    def __str__(self):
        target = self.object_repr or self.object_type
        return f"[{self.module}] {self.action} {target}".strip()
