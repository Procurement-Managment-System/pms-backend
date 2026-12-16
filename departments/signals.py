import logging

from django.conf import settings
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import Department


logger = logging.getLogger(__name__)


@receiver(post_save, sender=Department)
def create_preview_department_budget(sender, instance, created, **kwargs):
    """Give a newly-created active department a preview allocation."""
    if not created or not getattr(settings, "DEFAULT_DEPARTMENT_BUDGETS_ENABLED", False):
        return

    from configuration.default_budgets import ensure_default_department_budget

    try:
        ensure_default_department_budget(instance)
    except Exception:
        # A department creation should not fail because preview data could not
        # be generated. The startup seed/management command reports failures
        # explicitly so operators can repair them.
        logger.exception("Unable to create preview budget for department %s", instance.pk)
