from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from suppliers.models import SupplierAccount

from shared_auth.models import AuthIdentity


class Command(BaseCommand):
    help = "Link an existing staff account to its verified GreenHill Auth subject."

    def add_arguments(self, parser):
        parser.add_argument("user_id", type=int, help="Existing PMS user ID")
        parser.add_argument("subject", help="Verified subject from GreenHill Auth")

    @transaction.atomic
    def handle(self, *args, **options):
        issuer = settings.OIDC_ISSUER
        subject = options["subject"].strip()
        if not issuer or not subject or len(subject) > 255:
            raise CommandError("Configure OIDC_ISSUER and provide a valid Auth subject.")

        user = get_user_model().objects.select_for_update().filter(
            pk=options["user_id"], is_active=True,
        ).first()
        if user is None:
            raise CommandError("No active PMS account has that ID.")
        if SupplierAccount.objects.filter(user=user).exists() or user.groups.filter(
            name__iexact="Supplier",
        ).exists():
            raise CommandError("Supplier accounts do not use GreenHill staff sign-in.")

        if AuthIdentity.objects.filter(user=user).exclude(
            issuer=issuer, subject=subject,
        ).exists():
            raise CommandError("This PMS account already has a different identity link.")

        identity, created = AuthIdentity.objects.get_or_create(
            issuer=issuer, subject=subject, defaults={"user": user},
        )
        if identity.user_id != user.pk:
            raise CommandError("This Auth subject is already linked to another PMS account.")
        status = "Linked" if created else "Already linked"
        self.stdout.write(self.style.SUCCESS(f"{status} PMS user {user.pk}."))
