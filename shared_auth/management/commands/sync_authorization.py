"""Push PMS's default roles and permissions (shared_auth/authorization.py) to GreenHill Auth."""

from django.core.management.base import BaseCommand, CommandError

from shared_auth.auth_admin import AuthAdminError, sync_catalogue


class Command(BaseCommand):
    help = (
        "Create PMS's default permissions and roles in GreenHill Auth and give each role its "
        "default permissions. Changes made since by administrators are kept unless --reset is given."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help=(
                "Put every default role back to exactly its default permissions, and switch off "
                "PMS permissions in Auth that authorization.py no longer lists."
            ),
        )

    def handle(self, *args, reset=False, **options):
        try:
            data = sync_catalogue(reset=reset)
        except AuthAdminError as error:
            raise CommandError(error.message) from error
        summary = data.get("summary") or {}
        lines = [
            ("Permissions created", summary.get("permissions_created")),
            ("Permissions switched back on", summary.get("permissions_reactivated")),
            ("Permissions switched off", summary.get("permissions_retired")),
            ("Roles created", summary.get("roles_created")),
        ]
        for label, names in lines:
            if names:
                self.stdout.write(f"{label}: {', '.join(names)}.")
        self.stdout.write(
            f"Role permissions added: {summary.get('links_added', 0)}, removed: {summary.get('links_removed', 0)}."
        )
        self.stdout.write(self.style.SUCCESS(
            f"GreenHill Auth now holds {len(data.get('permissions', []))} PMS permissions "
            f"and {len(data.get('roles', []))} roles."
        ))
