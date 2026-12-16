from django.conf import settings
from django.db import models


class AuthIdentity(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='auth_identity',
    )
    issuer = models.URLField()
    subject = models.CharField(max_length=255)
    permission_codes = models.JSONField(default=list, blank=True)
    manages_roles = models.BooleanField(default=False)
    can_review_requests = models.BooleanField(default=False)
    can_approve_requests = models.BooleanField(default=False)
    grants_checked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['issuer', 'subject'],
                name='unique_shared_auth_identity',
            ),
        ]
