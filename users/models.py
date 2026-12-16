from django.contrib.auth.models import AbstractUser, Group, UserManager
from django.db import models, transaction

SYSTEM_ADMIN_ROLE = "System Administrator"


class PmsUserManager(UserManager):
    def create_superuser(self, username, email=None, password=None, **extra_fields):
        """Create a superuser with the role the frontend needs to open a workspace."""
        with transaction.atomic(using=self.db):
            user = super().create_superuser(username, email, password, **extra_fields)
            group, _ = Group.objects.using(user._state.db).get_or_create(name=SYSTEM_ADMIN_ROLE)
            user.groups.add(group)
        return user


class User(AbstractUser):
    """Project user model used by user-management and related domain apps."""
    phone = models.CharField(max_length=40, blank=True)
    photo_url = models.TextField(blank=True)
    objects = PmsUserManager()
