"""Create the standard staff roles for an environment without GreenHill sign-in."""
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand

STAFF_ROLES = (
    "Board Member",
    "Budget Holder",
    "Chief Financial Officer",
    "Contract Officer",
    "Department Head",
    "Deputy Head Teacher",
    "Finance",
    "General Manager",
    "General User",
    "Head of Admin",
    "Head of Department",
    "Head of School",
    "Operations Manager",
    "Procurement Officer",
    "Rector",
    "System Administrator",
)


class Command(BaseCommand):
    help = "Create any missing standard staff roles. Existing roles and users are not changed."

    def handle(self, *args, **options):
        created = [
            name for name in STAFF_ROLES
            if not Group.objects.filter(name__iexact=name).exists()
        ]
        for name in created:
            Group.objects.create(name=name)
        self.stdout.write(self.style.SUCCESS(
            f"Created: {', '.join(created)}." if created else "All staff roles already exist."
        ))
