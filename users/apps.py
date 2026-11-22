from django.apps import AppConfig
from django.db.models.signals import post_migrate


def ensure_standard_role_groups(sender, using, **kwargs):
    """Restore baseline role groups after test/database flush operations."""
    from django.contrib.auth.models import Group

    manager = Group.objects.using(using)
    manager.get_or_create(name="Supplier")
    manager.get_or_create(name="Store Manager")


class UsersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "users"

    def ready(self):
        post_migrate.connect(
            ensure_standard_role_groups,
            sender=self,
            dispatch_uid="users.ensure_standard_role_groups",
        )
