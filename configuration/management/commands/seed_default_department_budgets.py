"""Create a safe starter allocation for each active department."""

from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from configuration.models import BudgetAllocation, FinancialYear
from departments.models import CostCenter, Department


DEFAULT_AMOUNT = Decimal("1000000.00")


class Command(BaseCommand):
    help = "Create missing starter budget allocations for active departments."

    def add_arguments(self, parser):
        parser.add_argument("--amount", type=Decimal, default=DEFAULT_AMOUNT)

    @transaction.atomic
    def handle(self, *args, **options):
        amount = options["amount"]
        if amount <= 0:
            raise CommandError("--amount must be greater than zero.")
        today = date.today()
        year = FinancialYear.objects.filter(
            is_closed=False, start_date__lte=today, end_date__gte=today,
        ).order_by("-start_date").first()
        if year is None:
            year = FinancialYear.objects.create(
                name=f"Financial year {today.year}",
                start_date=date(today.year, 1, 1),
                end_date=date(today.year, 12, 31),
            )

        created_centres = created_allocations = 0
        for department in Department.objects.filter(
            is_active=True, activation_pending=False,
        ).order_by("pk"):
            code = f"DEFAULT-{department.code}"[:30]
            centre = CostCenter.objects.filter(code=code).first()
            if centre is None:
                centre = CostCenter.objects.create(
                    name=f"General budget - {department.name}",
                    code=code,
                    department=department,
                    campus=department.campus,
                )
                created_centres += 1
            elif centre.department_id != department.pk:
                raise CommandError(f"Cost-centre code {code!r} belongs to another department.")
            _, created = BudgetAllocation.objects.get_or_create(
                cost_center=centre, financial_year=year, defaults={"amount": amount},
            )
            created_allocations += int(created)

        self.stdout.write(self.style.SUCCESS(
            f"Default department budgets ready for {year.name}: "
            f"{created_centres} cost centres and {created_allocations} allocations created."
        ))
