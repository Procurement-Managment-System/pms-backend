"""Refresh every account's roles, school placements and shop grants from GreenHill Auth."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from shared_auth.access_sync import AccessSyncError, sync_access_from_auth


class Command(BaseCommand):
    help = "Pull everyone's PMS roles, placements and shop grants from GreenHill Auth."

    def handle(self, *args, **options):
        if not settings.PMS_SSO_ENABLED:
            self.stdout.write("GreenHill sign-in is off (PMS_SSO_ENABLED); nothing to sync.")
            return
        try:
            result = sync_access_from_auth()
        except AccessSyncError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(
            f"Synced GreenHill access: {result.refreshed} refreshed, "
            f"{result.provisioned} new, {result.revoked} removed, {len(result.failed)} failed."
        )
        if result.failed:
            raise CommandError(f"{len(result.failed)} account(s) could not be synced; see the log.")
