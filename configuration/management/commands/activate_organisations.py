from django.core.management.base import BaseCommand
from configuration.services import (
    activate_due_organisations,
    activate_due_configurations,
)


class Command(BaseCommand):
    help = "Activate approved organisation records and configurations whose effective date has arrived."

    def handle(self, *args, **options):
        self.stdout.write(
            f"Activated {activate_due_organisations()} organisation records."
        )
        self.stdout.write(f"Activated {activate_due_configurations()} configurations.")
