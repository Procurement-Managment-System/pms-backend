import hashlib
import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, Q
from django.db.models import CharField
from django.db.models.functions import Cast
from django.utils import timezone
from core.permissions import FINANCE_ROLE_PATTERN

from .models import Notification, NotificationChannel, NotificationEvent

logger = logging.getLogger(__name__)


def notification_requisitions(notifications):
    from requisitions.models import Requisition

    ids = {
        int(item.related_id) for item in notifications
        if item.related_type == "requisitions.Requisition" and item.related_id.isdecimal()
        and len(item.related_id) <= 19 and 0 < int(item.related_id) <= 9223372036854775807
    }
    return {str(item.pk): item for item in Requisition.objects.filter(pk__in=ids).select_related(
        "requester", "department", "current_level", "workflow_route",
    )}


def notification_action_required(notification, requisition, user, decisions):
    from rest_framework.exceptions import ValidationError
    from requisitions.services import approval_level_for_user

    if notification.event == NotificationEvent.BOARD_ATTENTION_REQUIRED:
        if requisition is None or notification.resolved_at or not user or not user.is_active:
            return False
        try:
            member = user.board_member
        except Exception:
            return False
        if not member.is_active:
            return False
        from evaluations.board_services import pending_board_level
        return pending_board_level(requisition) is not None

    if (notification.event == NotificationEvent.FINANCE_ESCALATION
            or notification.related_type != "requisitions.Requisition" or notification.resolved_at
            or not notification.approval_level_id or requisition is None
            or notification.submission_at != requisition.submitted_at):
        return False
    if requisition.pk not in decisions:
        try:
            decisions[requisition.pk] = approval_level_for_user(user, requisition)
        except ValidationError:
            decisions[requisition.pk] = None
    level = decisions[requisition.pk]
    return bool(level and level.pk == notification.approval_level_id)


@transaction.atomic
def mark_notification_read(notification, request):
    from audit.models import AuditLog
    from audit.services import record_audit

    notification = Notification.objects.select_for_update().get(pk=notification.pk, recipient=request.user)
    changed = not notification.is_read
    if changed:
        notification.is_read = True
        notification.read_at = timezone.now()
        notification.save(update_fields=["is_read", "read_at"])
        record_audit(
            action=AuditLog.Action.UPDATE, module="notifications", request=request, instance=notification,
            details="Notification marked as read.", changes={"is_read": {"from": False, "to": True}},
        )
    return notification, changed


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


@transaction.atomic
def notify_user(
    user,
    *,
    event=NotificationEvent.GENERAL,
    title,
    message,
    channel=NotificationChannel.IN_APP,
    related=None,
    deduplication_key=None,
    approval_level=None,
    submission_at=None,
    due_at=None,
):
    related_type = ""
    related_id = ""
    if related is not None:
        related_type = related._meta.label
        related_id = str(related.pk)
    values = dict(
        recipient=user,
        event=event,
        title=title,
        message=message,
        channel=channel,
        related_type=related_type,
        related_id=related_id,
        approval_level=approval_level,
        submission_at=submission_at,
        due_at=due_at,
    )
    if deduplication_key:
        key = hashlib.sha256(f"{user.pk}:{channel}:{deduplication_key}".encode()).hexdigest()
        notification = Notification.objects.filter(deduplication_key=key).first()
        if notification is not None:
            return notification
        # Adopt an existing pre-migration alert instead of notifying the user twice.
        legacy = Notification.objects.select_for_update().filter(
            recipient=user, event=event, channel=channel, related_type=related_type,
            related_id=related_id, deduplication_key__isnull=True, approval_level__isnull=True,
            created_at__gte=submission_at, resolved_at__isnull=True,
        ).first() if submission_at is not None else None
        if legacy is not None:
            for name in ("approval_level", "submission_at", "due_at"):
                setattr(legacy, name, values[name])
            legacy.deduplication_key = key
            legacy.resolved_at = None
            legacy.save(update_fields=["approval_level", "submission_at", "due_at", "deduplication_key", "resolved_at"])
            return legacy
        notification, created = Notification.objects.get_or_create(deduplication_key=key, defaults=values)
    else:
        notification = Notification.objects.create(**values)
        created = True
    if created and channel == NotificationChannel.IN_APP:
        deliver_notification(notification.pk)
        notification.refresh_from_db()
    return notification


def notify_users(users, *, event, title, message, channel=NotificationChannel.IN_APP, related=None, **workflow):
    return [
        notify_user(
            user,
            event=event,
            title=title,
            message=message,
            channel=channel,
            related=related,
            **workflow,
        )
        for user in {user.pk: user for user in users}.values()
    ]


def notify_staff(*, event, title, message, related=None, exclude_user=None, exclude_user_ids=(), **workflow):
    """Notify all active administrators (in-app)."""

    User = get_user_model()
    admins = User.objects.filter(is_active=True).filter(
        Q(is_staff=True) | Q(is_superuser=True)
    )
    if exclude_user is not None:
        admins = admins.exclude(pk=exclude_user.pk)
    admins = admins.exclude(pk__in=exclude_user_ids)
    return notify_users(admins, event=event, title=title, message=message, related=related, **workflow)


@transaction.atomic
def deliver_notification(notification_id):
    """Record in-app inbox delivery; retries never create another alert."""
    notification = Notification.objects.select_for_update().get(pk=notification_id)
    if notification.delivery_status == Notification.DeliveryStatus.DELIVERED or notification.resolved_at:
        return notification
    notification.delivery_attempts += 1
    notification.last_attempt_at = timezone.now()
    if notification.channel != NotificationChannel.IN_APP:
        notification.last_error = "This delivery worker supports in-app notifications only."
    elif not notification.recipient.is_active:
        notification.last_error = "The recipient is inactive."
    else:
        notification.last_error = ""
    notification.delivery_status = (
        Notification.DeliveryStatus.FAILED if notification.last_error else Notification.DeliveryStatus.DELIVERED
    )
    notification.delivered_at = None if notification.last_error else notification.last_attempt_at
    notification.save(update_fields=[
        "delivery_status", "delivery_attempts", "last_attempt_at", "last_error", "delivered_at",
    ])
    return notification


def approval_deadline(requisition, level):
    """Use the stage SLA, measured from entry into the current approval step."""
    from configuration.models import EscalationRule
    from configuration.services import get_setting
    from requisitions.services import current_approval_levels, current_round_reviews

    levels = current_approval_levels(requisition)
    previous = current_round_reviews(requisition).exclude(
        level_id__in=[item.pk for item in levels],
    ).order_by("-created_at", "-pk").first()
    entered_at = previous.created_at if previous else requisition.submitted_at
    if entered_at is None:
        return None
    from approvals.routing import escalation_rule
    rule = escalation_rule(requisition, level)
    delay = timedelta(hours=rule.escalate_after_hours) if rule else timedelta(
        days=max(0, int(get_setting("approvals.reminder_days", 2))),
    )
    return entered_at + delay


def resolve_approval_notifications(requisition, *, reset=False):
    from requisitions.services import pending_approval_levels

    pending_ids = [level.pk for level in pending_approval_levels(requisition)]
    notifications = Notification.objects.filter(
        related_type=requisition._meta.label, related_id=str(requisition.pk),
        event__in=[NotificationEvent.APPROVAL_REQUEST, NotificationEvent.APPROVAL_OVERDUE],
        resolved_at__isnull=True,
    )
    if not reset:
        notifications = notifications.filter(approval_level__isnull=False).exclude(
            submission_at=requisition.submitted_at, approval_level_id__in=pending_ids,
        )
    return notifications.update(resolved_at=timezone.now())


def reconcile_document_approvals():
    """Refresh inbox recipients when cover starts, ends or is edited."""
    from configuration.models import ConfigurationChange, BudgetSubmission
    from configuration.services import configuration_cover
    from configuration.budget_documents import budget_cover
    from catalogue.models import CatalogueSubmission
    from catalogue.services import catalogue_cover
    created = 0
    groups = [
        (ConfigurationChange, {'status': 'Pending review'}, configuration_cover, 'Configuration approval required'),
        (BudgetSubmission, {'status__in': ['Pending Finance', 'Pending CFO']}, budget_cover, 'Budget approval required'),
        (CatalogueSubmission, {'status': 'Pending'}, catalogue_cover, 'Catalogue awaiting Finance approval'),
    ]
    for model, filters, resolver, title in groups:
        for pk in model.objects.filter(**filters).values_list('pk', flat=True).iterator():
            with transaction.atomic():
                item = model.objects.select_for_update().filter(pk=pk, **filters).first()
                if not item:
                    continue
                recipients = {actor.pk: actor for _, actor, _ in resolver(item)}
                inbox = Notification.objects.filter(related_type=item._meta.label, related_id=str(pk), event=NotificationEvent.APPROVAL_REQUEST)
                inbox.exclude(recipient_id__in=recipients).filter(resolved_at__isnull=True).update(resolved_at=timezone.now())
                for actor in recipients.values():
                    existing = inbox.filter(recipient=actor).order_by('-created_at').first()
                    if existing:
                        if existing.resolved_at:
                            inbox.filter(pk=existing.pk).update(resolved_at=None)
                        continue
                    notify_user(actor, event=NotificationEvent.APPROVAL_REQUEST, title=title,
                        message='An approval is waiting in your approval queue.', related=item,
                        deduplication_key=f'document-cover:{item._meta.label}:{pk}:{item.status}')
                    created += 1
    return created


def process_finance_notifications(*, now=None, max_attempts=3):
    """Reconcile pending Finance alerts and emit one overdue alert per stage/round."""
    from rest_framework.exceptions import ValidationError
    from requisitions.models import Requisition
    from requisitions.services import alert_approvers, get_approvers, pending_approval_levels

    now = now or timezone.now()
    result = {"created": 0, "retried": 0, "skipped": 0}
    active_requests = Requisition.objects.filter(status=Requisition.Status.SUBMITTED).annotate(
        notification_id=Cast("pk", CharField()),
    )
    Notification.objects.filter(
        related_type="requisitions.Requisition", resolved_at__isnull=True,
        event__in=[NotificationEvent.APPROVAL_REQUEST, NotificationEvent.APPROVAL_OVERDUE],
    ).exclude(related_id__in=active_requests.values("notification_id")).update(resolved_at=now)
    candidates = Requisition.objects.filter(status=Requisition.Status.SUBMITTED).values_list("pk", flat=True)
    for pk in candidates.iterator():
        try:
            with transaction.atomic():
                requisition = Requisition.objects.select_for_update().get(pk=pk)
                levels = pending_approval_levels(requisition)
                resolve_approval_notifications(requisition)
                before = Notification.objects.filter(related_type=requisition._meta.label, related_id=str(pk)).count()
                for level in levels:
                    active_ids = [actor.pk for actor in get_approvers(level, requisition)]
                    stage_inbox = Notification.objects.filter(
                        related_type=requisition._meta.label, related_id=str(pk),
                        approval_level=level, submission_at=requisition.submitted_at,
                        event=NotificationEvent.APPROVAL_REQUEST,
                    )
                    stage_inbox.exclude(recipient_id__in=active_ids).filter(resolved_at__isnull=True).update(resolved_at=now)
                    stage_inbox.filter(recipient_id__in=active_ids, resolved_at__isnull=False).update(resolved_at=None)
                    alert_approvers(level, requisition)
                    due_at = approval_deadline(requisition, level)
                    if due_at is not None and due_at <= now:
                        from approvals.routing import escalation_recipients
                        rule, recipients = escalation_recipients(requisition, level, now=now)
                        if not rule or rule.notify_delegator or not recipients:
                            alert_approvers(level, requisition, overdue=True)
                        if recipients:
                            notify_users(recipients, event=NotificationEvent.APPROVAL_OVERDUE,
                                title='Approval escalated',
                                message=f"'{requisition.title}' is overdue at {level.name}.", related=requisition,
                                approval_level=level, submission_at=requisition.submitted_at, due_at=due_at,
                                deduplication_key=f'escalation:{requisition.pk}:{requisition.submitted_at}:{level.pk}:{rule.pk}:{rule.updated_at}')
                            from audit.services import record_audit
                            from audit.models import AuditLog
                            marker = f'Escalation rule {rule.pk} applied to stage {level.pk}, round {requisition.submitted_at}, version {rule.updated_at}.'
                            if not AuditLog.objects.filter(object_type=requisition._meta.label, object_id=str(requisition.pk), details=marker).exists():
                                record_audit(action='other', module='approvals', instance=requisition, details=marker,
                                    changes={'escalated_to': {'from': None, 'to': [u.pk for u in recipients]}})
                result["created"] += Notification.objects.filter(
                    related_type=requisition._meta.label, related_id=str(pk),
                ).count() - before
        except ValidationError:
            result["skipped"] += 1
            logger.warning("Skipped invalid procurement workflow for requisition %s", pk)
    retries = Notification.objects.filter(
        channel=NotificationChannel.IN_APP, resolved_at__isnull=True,
        delivery_status__in=[Notification.DeliveryStatus.PENDING, Notification.DeliveryStatus.FAILED],
        delivery_attempts__lt=max_attempts,
    ).filter(Q(last_attempt_at__isnull=True) | Q(last_attempt_at__lte=now - timedelta(minutes=5)))
    pending = list(retries.select_related("recipient"))
    requisitions = notification_requisitions(pending)
    for notification in pending:
        if not notification_action_required(
            notification, requisitions.get(notification.related_id), notification.recipient, {},
        ):
            continue
        delivered = deliver_notification(notification.pk)
        result["retried"] += int(delivered.delivery_attempts > notification.delivery_attempts)
    result['created'] += reconcile_document_approvals()
    return result
