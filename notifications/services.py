from django.contrib.auth import get_user_model
from django.db.models import Q

from .models import Notification, NotificationChannel, NotificationEvent


def render(template, context=None):
    """Render subject/body strings from a template with a context mapping."""

    context = context or {}
    subject = template.subject_template
    body = template.body_template
    if context:
        try:
            subject = subject.format(**context)
            body = body.format(**context)
        except (KeyError, IndexError, ValueError):
            pass
    return subject, body


def notify_user(
    user,
    *,
    event=NotificationEvent.GENERAL,
    title,
    message,
    channel=NotificationChannel.IN_APP,
    related=None,
):
    related_type = ""
    related_id = ""
    if related is not None:
        related_type = related._meta.label
        related_id = str(related.pk)
    return Notification.objects.create(
        recipient=user,
        event=event,
        title=title,
        message=message,
        channel=channel,
        related_type=related_type,
        related_id=related_id,
    )


def notify_users(users, *, event, title, message, channel=NotificationChannel.IN_APP, related=None):
    return [
        notify_user(
            user,
            event=event,
            title=title,
            message=message,
            channel=channel,
            related=related,
        )
        for user in users
    ]


def notify_staff(*, event, title, message, related=None, exclude_user=None):
    """Notify all active administrators (in-app)."""

    User = get_user_model()
    admins = User.objects.filter(is_active=True).filter(
        Q(is_staff=True) | Q(is_superuser=True)
    )
    if exclude_user is not None:
        admins = admins.exclude(pk=exclude_user.pk)
    return notify_users(admins, event=event, title=title, message=message, related=related)
