"""Tests for configuration API permissions, validation, and seeded workflows."""
from datetime import date, timedelta

from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from audit.models import AuditLog
from notifications.models import Notification
from .serializers import FinancialPeriodSerializer
from .models import FinancialPeriod, ProcurementRule, SystemSetting, WorkflowRoute

User = get_user_model()


class ProcurementConfigurationAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="config-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="config-clerk", password="pass12345")

    @requires_auth
    def test_read_requires_authentication(self):
        response = self.client.get("/api/system-settings/")
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_authenticated_non_admin_can_read(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/system-settings/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @requires_auth
    def test_non_admin_cannot_write(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            "/api/procurement-rules/",
            {"name": "X", "code": "X", "procurement_method": "direct"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_creates_setting_and_records_audit_and_notification(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/system-settings/",
            {
                "key": "procurement.test_flag",
                "label": "Test Flag",
                "value": "true",
                "value_type": "boolean",
                "group": "procurement",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        from audit.models import AuditLog
        from notifications.models import Notification

        self.assertTrue(AuditLog.objects.filter(module="configuration", action="create").exists())
        self.assertTrue(Notification.objects.filter(
            event="procurement_config_changed", recipient=self.admin
        ).exists())

    def test_update_creates_change_diff(self):
        self.client.force_authenticate(self.admin)
        setting = SystemSetting.objects.create(
            key="procurement.foo", label="Foo", value="1", value_type="integer"
        )
        response = self.client.patch(
            f"/api/system-settings/{setting.id}/", {"value": "2"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        from audit.models import AuditLog

        log = AuditLog.objects.filter(
            module="configuration", action="update", object_id=str(setting.id)
        ).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.changes["value"]["from"], "1")
        self.assertEqual(log.changes["value"]["to"], "2")

    def test_invalid_boolean_value_is_rejected(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/system-settings/",
            {"key": "procurement.bad", "label": "Bad", "value": "maybe", "value_type": "boolean"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("value", response.data)

    def test_procurement_rule_rejects_invalid_amount_band(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/procurement-rules/",
            {
                "name": "Bad Band", "code": "BADBAND",
                "procurement_method": "direct", "min_amount": "100", "max_amount": "10",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("max_amount", response.data)

    @requires_auth
    def test_overview_requires_admin(self):
        self.client.force_authenticate(self.user)
        self.assertEqual(
            self.client.get("/api/configuration/overview/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/configuration/overview/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("counts", response.data)
        self.assertIn("settings", response.data)

    def test_seed_command_is_idempotent(self):
        call_command("seed_procurement_config", verbosity=0)
        call_command("seed_procurement_config", verbosity=0)
        self.assertEqual(ApprovalLevel.objects.count(), 5)
        self.assertEqual(ProcurementRule.objects.count(), 4)
        self.assertEqual(SystemSetting.objects.count(), 11)
        self.assertEqual(WorkflowRoute.objects.count(), 3)

    def test_workflow_route_contains_ordered_stages(self):
        call_command("seed_procurement_config", verbosity=0)
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/workflow-routes/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        goods = next(route for route in response.data["results"] if route["code"] == "GOODS")
        self.assertEqual(len(goods["stages"]), 3)
        self.assertEqual(goods["stages"][0]["order"], 1)


class FinancialPeriodTests(APITestCase):
    def setUp(self):
        self.today = date.today()
        self.admin = User.objects.create_user(
            username="financial-period-admin", password="test-pass", is_staff=True
        )

    def year_payload(self, *, code="TEST-YEAR", start_date=None, end_date=None, parent=None):
        return {
            "name": "Test financial year",
            "code": code,
            "kind": FinancialPeriod.Kind.FINANCIAL_YEAR,
            "parent": parent,
            "start_date": (start_date or self.today - timedelta(days=30)).isoformat(),
            "end_date": (end_date or self.today + timedelta(days=30)).isoformat(),
        }

    def create_year(self, *, code="TEST-YEAR", start_date=None, end_date=None):
        return FinancialPeriod.objects.create(
            name="Test financial year",
            code=code,
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=start_date or self.today - timedelta(days=30),
            end_date=end_date or self.today + timedelta(days=30),
        )

    def test_start_date_must_precede_end_date(self):
        payload = self.year_payload(
            start_date=self.today,
            end_date=self.today,
        )
        serializer = FinancialPeriodSerializer(data=payload)
        self.assertFalse(serializer.is_valid())
        self.assertIn("start_date", serializer.errors)

        period = FinancialPeriod(
            name=payload["name"],
            code=payload["code"],
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today,
            end_date=self.today,
        )
        with self.assertRaises(ValidationError):
            period.full_clean()

    def test_budget_period_and_financial_year_parent_rules(self):
        year = self.create_year(code="PARENT-YEAR")
        budget_parent = FinancialPeriod.objects.create(
            name="Nested budget period",
            code="BUDGET-PARENT",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=year,
            start_date=self.today - timedelta(days=10),
            end_date=self.today + timedelta(days=10),
        )

        missing_parent = FinancialPeriodSerializer(
            data={
                "name": "Term without parent",
                "code": "NO-PARENT-TERM",
                "kind": FinancialPeriod.Kind.BUDGET_PERIOD,
                "start_date": (self.today - timedelta(days=2)).isoformat(),
                "end_date": (self.today + timedelta(days=2)).isoformat(),
            }
        )
        self.assertFalse(missing_parent.is_valid())
        self.assertIn("parent", missing_parent.errors)

        wrong_parent = FinancialPeriodSerializer(
            data={
                "name": "Term with non-year parent",
                "code": "WRONG-PARENT-TERM",
                "kind": FinancialPeriod.Kind.BUDGET_PERIOD,
                "parent": budget_parent.pk,
                "start_date": (self.today - timedelta(days=2)).isoformat(),
                "end_date": (self.today + timedelta(days=2)).isoformat(),
            }
        )
        self.assertFalse(wrong_parent.is_valid())
        self.assertIn("parent", wrong_parent.errors)

        year_with_parent = FinancialPeriodSerializer(
            data=self.year_payload(code="YEAR-WITH-PARENT", parent=year.pk)
        )
        self.assertFalse(year_with_parent.is_valid())
        self.assertIn("parent", year_with_parent.errors)

    def test_budget_period_must_fit_inside_parent_dates(self):
        year = self.create_year(code="TERM-BOUNDARY-YEAR")
        serializer = FinancialPeriodSerializer(
            data={
                "name": "Out of range term",
                "code": "OUT-OF-RANGE-TERM",
                "kind": FinancialPeriod.Kind.BUDGET_PERIOD,
                "parent": year.pk,
                "start_date": (year.start_date - timedelta(days=1)).isoformat(),
                "end_date": (self.today + timedelta(days=1)).isoformat(),
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("__all__", serializer.errors)

        period = FinancialPeriod(
            name="Out of range term",
            code="OUT-OF-RANGE-MODEL-TERM",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=year,
            start_date=year.start_date - timedelta(days=1),
            end_date=self.today + timedelta(days=1),
        )
        with self.assertRaises(ValidationError):
            period.full_clean()

    def test_financial_years_and_sibling_terms_cannot_overlap(self):
        existing_year = self.create_year(code="OVERLAP-YEAR")
        overlapping_year = FinancialPeriodSerializer(
            data=self.year_payload(
                code="OVERLAPPING-YEAR",
                start_date=self.today - timedelta(days=5),
                end_date=self.today + timedelta(days=40),
            )
        )
        self.assertFalse(overlapping_year.is_valid())
        with self.assertRaises(ValidationError):
            FinancialPeriod(
                name="Overlapping financial year",
                code="OVERLAPPING-MODEL-YEAR",
                kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
                start_date=self.today - timedelta(days=5),
                end_date=self.today + timedelta(days=40),
            ).full_clean()

        term = FinancialPeriod.objects.create(
            name="Existing term",
            code="EXISTING-TERM",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=existing_year,
            start_date=self.today - timedelta(days=10),
            end_date=self.today + timedelta(days=10),
        )
        overlapping_term_data = {
            "name": "Overlapping term",
            "code": "OVERLAPPING-TERM",
            "kind": FinancialPeriod.Kind.BUDGET_PERIOD,
            "parent": existing_year.pk,
            "start_date": (self.today + timedelta(days=5)).isoformat(),
            "end_date": (self.today + timedelta(days=20)).isoformat(),
        }
        overlapping_term = FinancialPeriodSerializer(data=overlapping_term_data)
        self.assertFalse(overlapping_term.is_valid())
        with self.assertRaises(ValidationError):
            FinancialPeriod(
                name="Overlapping model term",
                code="OVERLAPPING-MODEL-TERM",
                kind=FinancialPeriod.Kind.BUDGET_PERIOD,
                parent=existing_year,
                start_date=self.today + timedelta(days=5),
                end_date=self.today + timedelta(days=20),
            ).full_clean()
        self.assertIsNotNone(term.pk)

    def test_code_must_be_unique(self):
        self.create_year(code="DUPLICATE-YEAR")
        duplicate_data = self.year_payload(code="DUPLICATE-YEAR")
        serializer = FinancialPeriodSerializer(data=duplicate_data)
        self.assertFalse(serializer.is_valid())
        self.assertIn("code", serializer.errors)

        duplicate = FinancialPeriod(
            name="Duplicate code year",
            code="DUPLICATE-YEAR",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today + timedelta(days=60),
            end_date=self.today + timedelta(days=90),
        )
        with self.assertRaises(ValidationError):
            duplicate.full_clean()

    def test_updating_year_dates_cannot_exclude_existing_terms(self):
        year = self.create_year(code="PATCH-YEAR")
        FinancialPeriod.objects.create(
            name="Contained term",
            code="PATCH-TERM",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=year,
            start_date=self.today - timedelta(days=1),
            end_date=self.today + timedelta(days=1),
        )

        response = self.client.patch(
            f"/api/financial-periods/{year.pk}/",
            {"start_date": self.today.isoformat()},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("end_date", response.data)

    def test_delete_year_with_terms_is_rejected_but_empty_year_and_term_can_be_deleted(self):
        year_with_terms = self.create_year(code="YEAR-WITH-TERMS")
        term = FinancialPeriod.objects.create(
            name="Deletable term",
            code="DELETABLE-TERM",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=year_with_terms,
            start_date=self.today - timedelta(days=2),
            end_date=self.today + timedelta(days=2),
        )

        response = self.client.delete(f"/api/financial-periods/{year_with_terms.pk}/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["detail"], "Financial years with terms cannot be deleted."
        )

        empty_year = self.create_year(
            code="EMPTY-YEAR",
            start_date=self.today + timedelta(days=60),
            end_date=self.today + timedelta(days=90),
        )
        response = self.client.delete(f"/api/financial-periods/{empty_year.pk}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(FinancialPeriod.objects.filter(pk=empty_year.pk).exists())

        response = self.client.delete(f"/api/financial-periods/{term.pk}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(FinancialPeriod.objects.filter(pk=term.pk).exists())

    def test_status_is_derived_from_dates_and_is_closed(self):
        past = FinancialPeriod.objects.create(
            name="Past period",
            code="STATUS-PAST",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today - timedelta(days=3),
            end_date=self.today - timedelta(days=1),
        )
        manually_closed = FinancialPeriod.objects.create(
            name="Manually closed period",
            code="STATUS-CLOSED",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today - timedelta(days=1),
            end_date=self.today + timedelta(days=1),
            is_closed=True,
        )
        upcoming = FinancialPeriod.objects.create(
            name="Upcoming period",
            code="STATUS-UPCOMING",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today + timedelta(days=2),
            end_date=self.today + timedelta(days=4),
        )
        active = FinancialPeriod.objects.create(
            name="Active period",
            code="STATUS-ACTIVE",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today,
            end_date=self.today + timedelta(days=1),
        )

        self.assertEqual(past.status, "closed")
        self.assertEqual(manually_closed.status, "closed")
        self.assertEqual(upcoming.status, "upcoming")
        self.assertEqual(active.status, "active")

    def test_year_filter_returns_correct_paginated_count(self):
        target_year = self.today.year - 5
        matching_date = date(target_year, 1, 1)
        FinancialPeriod.objects.create(
            name="Year filter match",
            code="FILTER-YEAR-MATCH",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=matching_date,
            end_date=date(target_year, 1, 2),
        )
        self.create_year(
            code="FILTER-YEAR-NONMATCH",
            start_date=self.today - timedelta(days=2),
            end_date=self.today + timedelta(days=2),
        )

        response = self.client.get(f"/api/financial-periods/?year={target_year}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["code"], "FILTER-YEAR-MATCH")

    def test_status_filter_returns_correct_paginated_count(self):
        FinancialPeriod.objects.create(
            name="Status active",
            code="FILTER-STATUS-ACTIVE",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today - timedelta(days=1),
            end_date=self.today + timedelta(days=1),
        )
        FinancialPeriod.objects.create(
            name="Status closed",
            code="FILTER-STATUS-CLOSED",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today - timedelta(days=3),
            end_date=self.today - timedelta(days=2),
        )
        FinancialPeriod.objects.create(
            name="Status upcoming",
            code="FILTER-STATUS-UPCOMING",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today + timedelta(days=2),
            end_date=self.today + timedelta(days=3),
        )

        response = self.client.get("/api/financial-periods/?status=active")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["code"], "FILTER-STATUS-ACTIVE")

    def test_kind_filter_returns_correct_paginated_count(self):
        year = self.create_year(code="FILTER-KIND-YEAR")
        term = FinancialPeriod.objects.create(
            name="Kind filter term",
            code="FILTER-KIND-TERM",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=year,
            start_date=self.today - timedelta(days=5),
            end_date=self.today + timedelta(days=5),
        )

        response = self.client.get(
            "/api/financial-periods/?kind=budget_period"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], term.pk)

    def test_search_filter_returns_correct_paginated_count(self):
        matching = self.create_year(code="FILTER-SEARCH-UNIQUE")
        self.create_year(code="FILTER-SEARCH-OTHER")

        response = self.client.get("/api/financial-periods/?search=UNIQUE")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], matching.pk)

    def test_create_records_audit_log_and_staff_notification(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/financial-periods/",
            self.year_payload(code="AUDIT-CREATE"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        period_id = str(response.data["id"])
        self.assertTrue(
            AuditLog.objects.filter(
                module="configuration",
                action="create",
                object_id=period_id,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                event="procurement_config_changed",
                related_id=period_id,
            ).exists()
        )

    def test_update_records_audit_log_and_staff_notification(self):
        self.client.force_authenticate(self.admin)
        period = self.create_year(code="AUDIT-UPDATE")
        response = self.client.patch(
            f"/api/financial-periods/{period.pk}/",
            {"is_closed": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            AuditLog.objects.filter(
                module="configuration",
                action="update",
                object_id=str(period.pk),
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                event="procurement_config_changed",
                related_id=str(period.pk),
            ).exists()
        )

    def test_delete_records_audit_log_and_staff_notification(self):
        self.client.force_authenticate(self.admin)
        period = self.create_year(
            code="AUDIT-DELETE",
            start_date=self.today + timedelta(days=60),
            end_date=self.today + timedelta(days=90),
        )
        response = self.client.delete(f"/api/financial-periods/{period.pk}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(
            AuditLog.objects.filter(
                module="configuration",
                action="delete",
                object_id=str(period.pk),
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                event="procurement_config_changed",
                related_id=str(period.pk),
            ).exists()
        )

    def test_seed_command_creates_periods_and_is_idempotent(self):
        call_command("seed_procurement_config", verbosity=0)
        call_command("seed_procurement_config", verbosity=0)

        expected = {
            "FY-2026": ("financial_year", None, "Financial year 2026"),
            "FY-2027": ("financial_year", None, "Financial year 2027"),
            "TERM-1-FY-2026": ("budget_period", "FY-2026", "Term 1"),
            "TERM-2-FY-2026": ("budget_period", "FY-2026", "Term 2"),
            "TERM-3-FY-2026": ("budget_period", "FY-2026", "Term 3"),
        }
        self.assertEqual(FinancialPeriod.objects.count(), len(expected))
        for code, (kind, parent_code, name) in expected.items():
            period = FinancialPeriod.objects.get(code=code)
            self.assertEqual(period.kind, kind)
            self.assertEqual(period.name, name)
            self.assertEqual(period.parent.code if period.parent else None, parent_code)