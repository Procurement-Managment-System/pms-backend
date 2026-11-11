from django.conf import settings
from django.db import models
from django.utils import timezone


class AuthIdentity(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='auth_identity',
    )
    issuer = models.URLField()
    subject = models.CharField(max_length=255)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['issuer', 'subject'],
                name='unique_shared_auth_identity',
            ),
        ]


class OAuthTokenSession(models.Model):
    """OAuth credentials tied to a hashed server-side PMS session key."""

    session_key_hash = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    access_token_encrypted = models.TextField()
    refresh_token_encrypted = models.TextField()
    id_token_encrypted = models.TextField()
    access_expires_at = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now)
    last_activity_at = models.DateTimeField(default=timezone.now)
