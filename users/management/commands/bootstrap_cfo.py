"""Create an independent CFO login without embedding credentials in the repository."""
import getpass
import os
import secrets

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = "Create a CFO account once; existing accounts and passwords are never overwritten."

    def add_arguments(self, parser):
        parser.add_argument("--username")
        parser.add_argument("--email")
        parser.add_argument("--name")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--from-env", action="store_true")
        mode.add_argument("--generate-password", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        password = os.environ.get("CFO_BOOTSTRAP_PASSWORD", "")
        if options["from_env"] and not password:
            self.stdout.write("CFO setup skipped: CFO_BOOTSTRAP_PASSWORD is not set.")
            return
        username = (options["username"] or os.environ.get("CFO_BOOTSTRAP_USERNAME", "cfo")).strip()
        email = (options["email"] or os.environ.get("CFO_BOOTSTRAP_EMAIL", "")).strip()
        name = (options["name"] or os.environ.get("CFO_BOOTSTRAP_NAME", "Chief Financial Officer")).strip()
        if not username:
            raise CommandError("A CFO username is required.")
        User = get_user_model()
        existing = User.objects.filter(username__iexact=username).first()
        if existing:
            if not existing.groups.filter(name__iregex=r"^(cfo|chief financial officer)$").exists():
                raise CommandError("That username belongs to a different account. Choose another CFO username.")
            if not existing.is_active:
                raise CommandError("The CFO account is inactive. Ask an administrator to review it.")
            self.stdout.write(f"CFO account '{existing.username}' already exists; its password and profile were preserved.")
            return
        generated = options["generate_password"]
        if generated:
            password = secrets.token_urlsafe(24)
        elif not password:
            password = getpass.getpass("New CFO password: ")
            if password != getpass.getpass("Confirm password: "):
                raise CommandError("Passwords do not match.")
        first, _, last = name.partition(" ")
        user = User(username=username, email=email, first_name=first, last_name=last,
                    is_active=True, is_staff=False, is_superuser=False)
        try:
            user.full_clean(exclude=["password", "last_login", "date_joined"])
            validate_password(password, user)
        except ValidationError as error:
            raise CommandError("; ".join(error.messages)) from error
        user.set_password(password)
        user.save()
        user.groups.add(Group.objects.get_or_create(name="Chief Financial Officer")[0])
        self.stdout.write(self.style.SUCCESS(f"Created CFO account '{username}'."))
        if generated:
            self.stdout.write(f"Temporary password: {password}")
