"""Link a batch of existing PMS accounts to verified GreenHill Auth subjects.

CSV format: ``pms_user_id,auth_subject``. Subjects must come from a trusted
Auth identity export or administrator. The command validates the whole file
before creating any links and never matches accounts by email.
"""

import csv

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from suppliers.models import SupplierAccount

from shared_auth.models import AuthIdentity


class Command(BaseCommand):
    help = "Link existing staff accounts from a verified CSV of PMS IDs and Auth subjects."

    def add_arguments(self, parser):
        parser.add_argument("csv_file", help="CSV with pms_user_id,auth_subject columns")

    @transaction.atomic
    def handle(self, *args, **options):
        issuer = settings.OIDC_ISSUER
        if not issuer:
            raise CommandError("Configure OIDC_ISSUER before linking staff identities.")

        rows = self._read_rows(options["csv_file"])
        if not rows:
            raise CommandError("The CSV contains no identity rows.")

        user_model = get_user_model()
        users = {}
        subjects = set()
        for line, user_id, subject in rows:
            if user_id in users:
                raise CommandError(f"CSV line {line}: duplicate PMS user ID.")
            if subject in subjects:
                raise CommandError(f"CSV line {line}: duplicate Auth subject.")
            users[user_id] = (line, subject)
            subjects.add(subject)

        locked_users = {
            user.pk: user
            for user in user_model.objects.select_for_update().filter(
                pk__in=users, is_active=True,
            ).prefetch_related("groups")
        }
        if len(locked_users) != len(users):
            missing = sorted(set(users) - set(locked_users))
            raise CommandError(f"CSV contains missing or inactive PMS user IDs: {missing}.")

        for user_id, (line, subject) in users.items():
            user = locked_users[user_id]
            if SupplierAccount.objects.filter(user=user).exists() or user.groups.filter(
                name__iexact="Supplier",
            ).exists():
                raise CommandError(f"CSV line {line}: supplier accounts cannot use staff SSO.")
            if AuthIdentity.objects.filter(user=user).exclude(
                issuer=issuer, subject=subject,
            ).exists():
                raise CommandError(f"CSV line {line}: PMS account already has another Auth link.")

        owners = {
            identity.subject: identity.user_id
            for identity in AuthIdentity.objects.select_for_update().filter(
                issuer=issuer, subject__in=subjects,
            )
        }
        for user_id, (line, subject) in users.items():
            owner_id = owners.get(subject)
            if owner_id is not None and owner_id != user_id:
                raise CommandError(f"CSV line {line}: Auth subject is already linked to another PMS account.")

        created = 0
        for user_id, (_line, subject) in users.items():
            _identity, was_created = AuthIdentity.objects.get_or_create(
                issuer=issuer,
                subject=subject,
                defaults={"user": locked_users[user_id]},
            )
            created += int(was_created)

        self.stdout.write(self.style.SUCCESS(
            f"Processed {len(rows)} staff identity rows; created {created} new links."
        ))

    @staticmethod
    def _read_rows(path):
        try:
            with open(path, newline="", encoding="utf-8-sig") as source:
                reader = csv.DictReader(source)
                expected = {"pms_user_id", "auth_subject"}
                if not reader.fieldnames or not expected.issubset(set(reader.fieldnames)):
                    raise CommandError("CSV header must include pms_user_id,auth_subject.")
                rows = []
                for line, row in enumerate(reader, start=2):
                    raw_id = (row.get("pms_user_id") or "").strip()
                    subject = (row.get("auth_subject") or "").strip()
                    if not raw_id.isdigit() or not subject or len(subject) > 255:
                        raise CommandError(f"CSV line {line}: provide a valid PMS user ID and Auth subject.")
                    rows.append((line, int(raw_id), subject))
                return rows
        except OSError as error:
            raise CommandError(f"Cannot read CSV file: {error}") from error
