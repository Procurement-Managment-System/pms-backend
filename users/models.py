from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    """Project user model used by user-management and related domain apps."""
    phone = models.CharField(max_length=40, blank=True)
    photo_url = models.TextField(blank=True)
