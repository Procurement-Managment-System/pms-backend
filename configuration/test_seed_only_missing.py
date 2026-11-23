"""P2(a): seed_procurement_config --only-missing never changes existing rows."""

from io import StringIO

from django.core.management import call_command
from django.forms.models import model_to_dict
from django.test import TestCase

from approvals.models import ApprovalLevel
from configuration.models import FinancialPeriod, ProcurementRule, SystemSetting, WorkflowRoute, WorkflowRouteStage
from notifications.models import NotificationTemplate

SEEDED_MODELS = (SystemSetting, FinancialPeriod, ApprovalLevel, ProcurementRule, WorkflowRoute, WorkflowRouteStage, NotificationTemplate)


def snapshot():
    return {model.__name__: sorted((model_to_dict(row) for row in model.objects.all()), key=lambda row: row["id"]) for model in SEEDED_MODELS}


class P2SeedOnlyMissingTests(TestCase):
    def seed(self, **options):
        call_command("seed_procurement_config", stdout=StringIO(), **options)

    def test_p2_only_missing_creates_every_row_on_an_empty_database(self):
        self.seed(only_missing=True)
        created = {name: len(rows) for name, rows in snapshot().items()}
        self.assertTrue(all(created.values()), created)
        # A normal run afterwards finds nothing missing.
        self.seed()
        self.assertEqual({name: len(rows) for name, rows in snapshot().items()}, created)

    def test_p2_only_missing_never_changes_an_existing_row(self):
        self.seed()
        period = FinancialPeriod.objects.get(code="FY-2026")
        period.name = "Changed by an administrator"
        period.is_closed = True
        period.save()
        rule = ProcurementRule.objects.order_by("id").first()
        rule.name = "Local threshold"
        rule.save()
        before = snapshot()
        self.seed(only_missing=True)
        self.assertEqual(snapshot(), before)

    def test_p2_only_missing_adds_a_deleted_row_back_without_touching_others(self):
        self.seed()
        template = NotificationTemplate.objects.order_by("id").first()
        template_name = template.name
        other = NotificationTemplate.objects.exclude(pk=template.pk).order_by("id").first()
        other.subject_template = "Edited subject"
        other.save()
        template.rules.all().delete()
        template.delete()
        self.seed(only_missing=True)
        self.assertTrue(NotificationTemplate.objects.filter(name=template_name).exists())
        other.refresh_from_db()
        self.assertEqual(other.subject_template, "Edited subject")

    def test_p2_default_run_still_refreshes_seed_rows(self):
        self.seed()
        period = FinancialPeriod.objects.get(code="FY-2026")
        period.name = "Changed"
        period.save()
        self.seed()
        period.refresh_from_db()
        self.assertEqual(period.name, "Financial year 2026")
