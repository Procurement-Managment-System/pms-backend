from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    """Project user model used by user-management and related domain apps."""
