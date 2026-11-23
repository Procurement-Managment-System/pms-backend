import json
from datetime import UTC, datetime, time, timedelta
from io import StringIO
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from configuration.models import ConfigurationChange, SystemSetting
from configuration.services import organisation_today
from departments.models import Department
from reports.models import ReportRun, ReportType
from requisitions.models import Requisition, RequisitionAttachment, RequisitionPayment

from .finance import DEFAULT_FINANCE_AUDIT_PAIRS, FINANCE_AUDIT_SETTING
from .models import AuditLog


@override_settings(PMS_OPEN_ACCESS=False)
class FinanceAuditTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.requester = users.create_user(username="requester-audit")
        cls.finance = users.create_user(username="finance-audit")
        cls.finance.groups.add(Group.objects.get_or_create(name="Finance")[0])
        cls.cfo = users.create_user(username="cfo-audit")
        cls.cfo.groups.add(Group.objects.get_or_create(name="Chief Financial Officer")[0])
        cls.department = Department.objects.create(name="Finance audit department", code="FIN-AUDIT")
        cls.requisition = Requisition.objects.create(
            requester=cls.requester, department=cls.department, status=Requisition.Status.APPROVED,
            title="Kitchen supplies",
        )
        cls.reference = f"REQ-{cls.requisition.pk:04d}"
        cls.url = reverse("finance-audit-log-list")
        cls.payment = RequisitionPayment.objects.create(
            requisition=cls.requisition, amount=25, supplier_name="Payee", payment_date=organisation_today(),
            transaction_reference="AUDIT-PAY-1", payment_method=RequisitionPayment.Method.BANK_TRANSFER,
            evidence="payments/audit.pdf", evidence_original_name="audit.pdf", evidence_sha256="a" * 64,
            confirmed_by=cls.finance,
        )
        cls.payment_entry = cls.log("finance", "create", target=cls.payment, actor=cls.finance)
        cls.document = RequisitionAttachment.objects.create(
            requisition=cls.requisition, original_name="invoice.pdf", file="test/invoice.pdf",
        )
        cls.document_entry = cls.log("finance", "update", target=cls.document, actor=cls.cfo)
        cls.validation = cls.log(
            "requisitions", "other", target=cls.requisition, actor=cls.finance,
            changes={"finance_budget_validation": {"to": {"is_sufficient": True}}},
        )
        cls.unrelated = [
            cls.log("catalogue", "update", object_type="catalogue.CatalogueItem"),
            cls.log("suppliers", "update", object_type="suppliers.Supplier"),
            cls.log("users", "update", object_type="users.User"),
            cls.log("configuration", "update", object_type="configuration.SystemSetting"),
            cls.log("requisitions", "update", target=cls.requisition, details="Edited requisition."),
        ]

    @staticmethod
    def log(module, action, *, target=None, **values):
        if target:
            values.update(object_type=target._meta.label, object_id=str(target.pk))
        return AuditLog.objects.create(module=module, action=action, **values)

    @staticmethod
    def detail(entry):
        return reverse("finance-audit-log-detail", args=[entry.pk])

    def setUp(self):
        self.client.force_authenticate(self.finance)

    def ids(self, **filters):
        response = self.client.get(self.url, filters)
        self.assertEqual(response.status_code, 200, response.data)
        return {row["id"] for row in response.data["results"]}

    def test_fin_010_finance_only_user_reads_finance_audit(self):
        self.assertEqual(self.ids(), {self.payment_entry.pk, self.document_entry.pk, self.validation.pk})
        for entry in (self.payment_entry, self.document_entry, self.validation):
            response = self.client.get(self.detail(entry))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["requisition"], {
                "reference": self.reference, "title": self.requisition.title,
                "department": self.department.name, "status": self.requisition.status,
            })
            self.assertNotIn("ip_address", response.data)
            self.assertNotIn("user_agent", response.data)
        for entry in self.unrelated:
            with self.subTest(module=entry.module):
                self.assertEqual(self.client.get(self.detail(entry)).status_code, 404)
        self.assertEqual(self.client.get(reverse("audit-log-list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("audit-log-detail", args=[self.payment_entry.pk])).status_code, 403)

    def test_fin_010_finance_workflow_events_are_distinguished_from_other_events(self):
        finance_level = ApprovalLevel.objects.create(name="Financial clearance", order=1, role="Finance")
        other_level = ApprovalLevel.objects.create(name="Procurement clearance", order=2, role="Procurement")
        approve = self.log(
            "requisitions", "approve", target=self.requisition,
            changes={"decision_level": {"to": finance_level.pk}},
        )
        reject = self.log(
            "requisitions", "reject", target=self.requisition,
            details="Requisition rejected at Finance level 'Review'. Reason: Invoice missing.",
        )
        returned = self.log(
            "requisitions", "return", target=self.requisition,
            details="Requisition returned for revision by Finance. Reason: Invoice missing.",
        )
        referred = self.log(
            "requisitions", "update", target=self.requisition,
            details="Budget Holder referred request for exception review: insufficient funds.",
        )
        authorized = self.log(
            "requisitions", "other", target=self.requisition,
            details="Exception route authorized. Reason: Use approved exception path.",
        )
        escalated = self.log(
            "approvals", "other", target=self.requisition,
            details=f"Escalation rule 17 applied to stage {finance_level.pk}, round details.",
        )
        other = self.log(
            "requisitions", "approve", target=self.requisition,
            changes={"decision_level": {"to": other_level.pk}},
        )
        submission = self.log("configuration", "update", object_type="configuration.BudgetSubmission")
        catalogue = self.log(
            "catalogue", "update", object_type="catalogue.CatalogueSubmission",
            details="Finance approved catalogue submission.",
        )
        school_change = ConfigurationChange.objects.create(
            tab="Schools & departments", record={"kind": "School"}, effective=organisation_today(),
        )
        cfo = self.log("configuration", "configure", target=school_change, details="Configuration proposal approved.")
        report = ReportRun.objects.create(report_type=ReportType.FINANCE_PAYMENTS, title="Finance payments")
        finance_report = self.log("reports", "view", target=report)
        self.assertTrue({
            approve.pk, reject.pk, returned.pk, referred.pk, authorized.pk, escalated.pk,
            submission.pk, catalogue.pk, cfo.pk, finance_report.pk,
        } <= self.ids())
        self.assertEqual(self.client.get(self.detail(other)).status_code, 404)
        self.assertIsNone(self.client.get(self.detail(cfo)).data["requisition"])

    def test_fin_010_filters_finance_audit_by_actor_action_module_and_requisition(self):
        self.assertEqual(self.ids(actor=self.cfo.pk), {self.document_entry.pk})
        self.assertEqual(self.ids(action="create"), {self.payment_entry.pk})
        self.assertEqual(self.ids(module="requisitions"), {self.validation.pk})
        self.assertEqual(
            self.ids(requisition_reference=self.reference.lower()),
            {self.payment_entry.pk, self.document_entry.pk, self.validation.pk},
        )
        self.assertEqual(self.ids(module="users"), set())
        self.assertEqual(self.ids(requisition_reference="REQ-999999"), set())
        for fields in ({"actor": "abc"}, {"requisition_reference": "PO-1"}, {"date_from": "invalid"},
                       {"date_from": organisation_today(), "date_to": organisation_today() - timedelta(days=1)}):
            with self.subTest(filters=fields):
                self.assertEqual(self.client.get(self.url, fields).status_code, 400)

    def test_fin_010_filters_inclusive_kampala_days(self):
        day = organisation_today() + timedelta(days=7)
        previous_day = day - timedelta(days=1)
        entries = []
        for moment in (
            datetime.combine(previous_day, time(20, 59, 59), UTC),
            datetime.combine(previous_day, time(21), UTC),
            datetime.combine(previous_day, time(22), UTC),
            datetime.combine(day, time(20, 59, 59), UTC),
            datetime.combine(day, time(21), UTC),
        ):
            with patch("django.utils.timezone.now", return_value=moment):
                entries.append(self.log("finance", "update").pk)
        self.assertEqual(self.ids(date_from=day, date_to=day), set(entries[1:4]))
        self.assertIn(entries[0], self.ids(date_from=previous_day, date_to=previous_day))
        self.assertEqual(self.ids(date_from=day + timedelta(days=1)), {entries[4]})

    def test_fin_010_paginates_newest_first_with_stable_ties(self):
        page_size = settings.REST_FRAMEWORK["PAGE_SIZE"]
        with patch("django.utils.timezone.now", return_value=datetime.combine(
            organisation_today() + timedelta(days=7), time(12), UTC,
        )):
            ids = [self.log("finance", "update").pk for _ in range(page_size + 2)]
        first = self.client.get(self.url)
        second = self.client.get(self.url, {"page": 2})
        self.assertEqual(first.data["count"], len(ids) + 3)
        self.assertEqual([row["id"] for row in first.data["results"]], ids[::-1][:page_size])
        self.assertEqual([row["id"] for row in second.data["results"]][:2], ids[1::-1])
        self.assertIsNotNone(first.data["next"])

    def test_fin_010_cfo_has_access_and_non_finance_roles_are_denied(self):
        self.client.force_authenticate(self.cfo)
        self.assertIn(self.validation.pk, self.ids())
        self.assertEqual(self.client.get(self.detail(self.validation)).status_code, 200)
        denied = [None, self.requester]
        for role in ("Supplier", "Store Manager", "Procurement Officer"):
            user = get_user_model().objects.create_user(username=f"audit-test-{role}")
            user.groups.add(Group.objects.get_or_create(name=role)[0])
            denied.append(user)
        for user in denied:
            with self.subTest(user=user):
                self.client.force_authenticate(user)
                self.assertEqual(self.client.get(self.url).status_code, 403)
                self.assertEqual(self.client.get(self.detail(self.validation)).status_code, 403)

    def test_fin_010_allowlist_override_and_missing_or_invalid_fallback(self):
        self.assertFalse(SystemSetting.objects.filter(key=FINANCE_AUDIT_SETTING).exists())
        self.assertIn(self.payment_entry.pk, self.ids())
        view = self.log("finance", "view")
        override = [["finance", "view"], ["users", "update"], ["catalogue", "update"]]
        setting = SystemSetting.objects.create(
            key=FINANCE_AUDIT_SETTING, value_type=SystemSetting.ValueType.JSON, value=json.dumps(override),
        )
        self.assertEqual(self.ids(), {view.pk})
        self.assertEqual(self.client.get(self.detail(self.payment_entry)).status_code, 404)
        setting.value = "[]"
        setting.save(update_fields=["value"])
        self.assertEqual(self.ids(), set())
        setting.value = '[["not a valid pair"]]'
        setting.save(update_fields=["value"])
        self.assertIn(self.payment_entry.pk, self.ids())

    def test_fin_010_seed_creates_allowlist_and_preserves_override(self):
        call_command("seed_procurement_config", stdout=StringIO())
        setting = SystemSetting.objects.get(key=FINANCE_AUDIT_SETTING)
        self.assertEqual(setting.cast_value(), [list(pair) for pair in DEFAULT_FINANCE_AUDIT_PAIRS])
        setting.value = "[]"
        setting.save(update_fields=["value"])
        call_command("seed_procurement_config", stdout=StringIO())
        setting.refresh_from_db()
        self.assertEqual(setting.cast_value(), [])

    def test_fin_010_audit_routes_never_modify_or_delete_existing_rows(self):
        before = list(AuditLog.objects.order_by("pk").values())
        admin = get_user_model().objects.create_user(username="audit-admin", is_staff=True)
        self.client.force_authenticate(admin)
        urls = (
            self.url, self.detail(self.payment_entry), reverse("audit-log-list"),
            reverse("audit-log-detail", args=[self.payment_entry.pk]),
        )
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200)
            for method in ("post", "put", "patch", "delete"):
                with self.subTest(url=url, method=method):
                    response = getattr(self.client, method)(url, {"details": "mutated"}, format="json")
                    self.assertEqual(response.status_code, 405)
        self.assertEqual(list(AuditLog.objects.order_by("pk").values()), before)
