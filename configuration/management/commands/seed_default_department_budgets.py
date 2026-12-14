"""Create safe starter allocations for active departments."""

from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from configuration.default_budgets import DEFAULT_AMOUNT, ensure_default_department_budget
from departments.models import Department



class Command(BaseCommand):
    help = "Create missing starter budget allocations for active departments."

    def add_arguments(self, parser):
        parser.add_argument(
            "--amount",
            type=Decimal,
            default=None,
            help=f"Override the starter amount (default: {DEFAULT_AMOUNT}).",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Run even when DEFAULT_DEPARTMENT_BUDGETS_ENABLED is false.",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        amount = options["amount"]
        if amount is None:
            amount = settings.DEFAULT_DEPARTMENT_BUDGET_AMOUNT
        if amount <= 0:
            raise CommandError("--amount must be greater than zero.")
        if not options["force"] and not settings.DEFAULT_DEPARTMENT_BUDGETS_ENABLED:
            self.stdout.write("Default department budgets are disabled; no changes made.")
            return

        created_centres = created_allocations = created_lines = 0
        for department in Department.objects.filter(
            is_active=True, activation_pending=False,
        ).order_by("pk"):
            before = department.cost_centers.filter(
                code=f"DEFAULT-{department.code}"[:30],
            ).exists()
            allocation, created, line_created = ensure_default_department_budget(
                department,
                force=True,
                amount=amount,
            )
            if allocation is None:
                raise CommandError(
                    f"Could not create the default budget for department {department.code!r}."
                )
            created_centres += int(not before)
            created_allocations += int(created)
            created_lines += int(line_created)

        self.stdout.write(self.style.SUCCESS(
            "Default department budgets ready: "
            f"{created_centres} cost centres, {created_allocations} allocations, "
            f"and {created_lines} budget lines created."
        ))
