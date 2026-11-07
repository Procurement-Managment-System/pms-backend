from django.core.management.base import BaseCommand
from configuration.services import activate_due_organisations


class Command(BaseCommand):
    help = "Activate approved schools, departments and cost centres whose effective date has arrived."

    def handle(self, *args, **options):
        self.stdout.write(f"Activated {activate_due_organisations()} organisation records.")
