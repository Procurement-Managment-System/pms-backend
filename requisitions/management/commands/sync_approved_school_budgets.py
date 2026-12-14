"""Mirror approved current-year school submissions into catalogue budget pools."""

from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from configuration.models import BudgetSubmission
from configuration.services import organisation_today
from requisitions.school_budget_bridge import sync_school_budget


class Command(BaseCommand):
    help = "Preview or mirror approved school budgets into the catalogue workflow pool."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Create missing approved catalogue budget pools.")
        parser.add_argument("--school", help="Exact school name to preview or sync.")

    def handle(self, *args, **options):
        if options["apply"] and not options["school"]:
            raise CommandError("Pass --school with the exact school name before applying a budget mirror.")
        today = organisation_today()
        pairs = BudgetSubmission.objects.filter(
            status="Approved", school__isnull=False,
            financial_year__is_closed=False,
            financial_year__start_date__lte=today,
            financial_year__end_date__gte=today,
        )
        if options["school"]:
            pairs = pairs.filter(school__name__iexact=options["school"].strip())
        pairs = pairs.values_list("school_id", "financial_year_id").distinct().order_by("school_id", "financial_year_id")
        if not pairs:
            self.stdout.write("No approved school budget submissions for the current financial year.")
            return

        for school_id, year_id in pairs:
            with transaction.atomic():
                result = sync_school_budget(school_id, year_id, apply=options["apply"])
            status = result["status"]
            if status in {"ready", "created"}:
                amount = Decimal(result["amount"])
                verb = "Created" if status == "created" else "Ready to create"
                self.stdout.write(f"{verb}: {result['school']} FY {year_id}, {amount:.2f} ({result['submission_count']} approved submission(s)).")
            else:
                self.stdout.write(f"Skipped school {school_id} FY {year_id}: {status}.")

        if not options["apply"]:
            self.stdout.write("Preview only. Pass --apply to create missing pools.")
