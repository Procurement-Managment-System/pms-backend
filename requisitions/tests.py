"""Tests for the requisitions app: the shared workflow, emergency escalation
(REQ-05), a Department Head's own requests (DH-002 / DH-003) and the request
review (DH-004)."""
import shutil
import tempfile
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from core.testing import TemporaryMediaMixin, requires_auth

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import close_old_connections, connection
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import (
    APIClient,
    APIRequestFactory,
    APITestCase,
    APITransactionTestCase,
)

from approvals.models import ApprovalLevel, ApprovalRule
from audit.models import AuditLog
from catalogue.models import CatalogueItem
from configuration.models import BudgetAllocation, BudgetLine, FinancialYear
from configuration.services import organisation_today
from departments.models import CostCenter, Department
from notifications.models import Notification, NotificationEvent
from reports.models import ReportRun, ReportType

from configuration.models import WorkflowRoute, WorkflowRouteStage

from .services import approval_level_for_user, is_finance_level

from .models import (
    FinanceBudgetValidation,
    Requisition,
    RequisitionAttachment,
    RequisitionItem,
    RequisitionPayment,
    RequisitionReview,
    SpecificationDelegation,
)
from .serializers import RequisitionAttachmentSerializer

User = get_user_model()

BASE = "/api/requisitions/"
MY_BASE = "/api/requisitions/my/"
REVIEW_BASE = "/api/requisitions/review/"
BUDGET_BASE = "/api/requisitions/budget/"
FINANCE_REVIEW_BASE = "/api/finance/review/"

# Uploaded test files are written here and removed when the tests finish.
# Keep them under the ignored private media folder so Windows test runners can
# write to them even when the system temporary directory is restricted.
TEST_MEDIA_ROOT = Path(__file__).resolve().parent / "private_media" / "test-media"
MEDIA_TMP = str(TEST_MEDIA_ROOT / "requisitions")
ATTACHMENT_FILE_MEDIA_TMP = str(TEST_MEDIA_ROOT / "requisition-attachments")

def make_user(name):
    """Create a user using whatever field your User model logs in with."""
    field = User.USERNAME_FIELD
    value = f"{name}@example.com" if field == "email" else name
    return User.objects.create_user(**{field: value}, password="pass12345")


def pdf(name="quote.pdf", content=b"%PDF-1.4 test document"):
    return SimpleUploadedFile(name, content, content_type="application/pdf")


class RequisitionTestBase(TemporaryMediaMixin, APITestCase):
    def setUp(self):
        self.user = make_user("angella")
        self.other_user = make_user("someone")
        self.client.force_authenticate(self.user)

        self.head = make_user("depthead")
        self.department = Department.objects.create(
            name="Science", code="SCI", head=self.head
        )

        self.goods_item = CatalogueItem.objects.create(
            name="Office chair", type=CatalogueItem.ItemType.GOODS
        )
        self.services_item = CatalogueItem.objects.create(
            name="Cleaning", type=CatalogueItem.ItemType.SERVICES
        )
        self.inactive_item = CatalogueItem.objects.create(
            name="Old desk", type=CatalogueItem.ItemType.GOODS, is_active=False
        )

    def payload(self, **overrides):
        data = {
            "title": "Office chairs",
            "department": self.department.id,
            "request_type": "goods",
            "items": [
                {
                    "catalogue_item": self.goods_item.id,
                    "quantity": 5,
                    "estimated_unit_cost": "10.00",
                }
            ],
        }
        data.update(overrides)
        return data

    def make_requisition(self, user=None, with_items=True, with_cost=True):
        requisition = Requisition.objects.create(
            requester=user or self.user,
            department=self.department,
            title="Test request",
            request_type=Requisition.RequestType.GOODS,
        )
        if with_items:
            RequisitionItem.objects.create(
                requisition=requisition,
                catalogue_item=self.goods_item,
                quantity=2,
                estimated_unit_cost=Decimal("10.00") if with_cost else None,
            )
        return requisition

    def validate_budget_if_finance(self, requisition, actor):
        """Exercise the separate Finance action before test helper approvals."""
        requisition.refresh_from_db()
        role = requisition.current_level.role.strip().lower() if requisition.current_level else ""
        if role in {"finance", "finance officer", "cfo", "chief financial officer"}:
            self.client.force_authenticate(actor)
            response = self.client.post(
                f"{BASE}{requisition.pk}/finance-budget-validation/", format="json"
            )
            if response.status_code not in (status.HTTP_200_OK, status.HTTP_201_CREATED):
                return response
        return None


class SolicitationSetup:
    url = BASE + "solicitations/"

    def setUp(self):
        RequisitionTestBase.setUp(self)
        from suppliers.models import Supplier

        from configuration.models import ProcurementRule

        from .models import Solicitation

        for kind, _ in Solicitation.Kind.choices:
            ProcurementRule.objects.create(
                name=kind, code=f"TEST-{kind}", procurement_method=kind.lower(),
                minimum_quotes=1 if kind == Solicitation.Kind.DIRECT else 3,
            )
        self.officer = make_user("publishingofficer")
        self.officer.groups.add(Group.objects.create(name="Procurement Officer"))
        self.suppliers = [Supplier.objects.create(name=f"Supplier {i}", email=f"supplier{i}@example.com") for i in range(3)]
        self.requisition = RequisitionTestBase.make_requisition(self)
        self.requisition.items.update(estimated_unit_cost=100)
        self.requisition.status = Requisition.Status.APPROVED
        self.requisition.save(update_fields=["status"])
        self.client.force_authenticate(self.officer)

    def draft(self, **overrides):
        data = {
            "requisition": self.requisition.pk, "kind": "RFQ",
            "instructions": "Supply the listed items. Include delivery terms.",
            "closing_at": (timezone.now() + timedelta(days=7)).isoformat(),
        }
        data.update(overrides)
        return self.client.post(self.url, data, format="json")

    def publish(self, pk, suppliers=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                f"{self.url}{pk}/publish/",
                {"suppliers": suppliers if suppliers is not None else [item.pk for item in self.suppliers]},
                format="json",
            )

    def published(self):
        from .models import Solicitation

        response = self.draft()
        self.assertEqual(response.status_code, 201, response.data)
        response = self.publish(response.data["id"])
        self.assertEqual(response.status_code, 200, response.data)
        return Solicitation.objects.get(pk=response.data["id"])

    def supplier_url(self, solicitation):
        return reverse("supplier-solicitation", args=[solicitation.invitations.first().token])


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class SolicitationTests(SolicitationSetup, RequisitionTestBase):
    def test_publish_is_idempotent_and_delivers_private_invitations(self):
        from django.core import mail
        from .models import SolicitationInvitation

        solicitation = self.published()
        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual(solicitation.invitations.filter(delivery_status="SENT").count(), 3)
        self.assertEqual(solicitation.published_by, self.officer)
        first = solicitation.invitations.first()
        self.assertIn(str(first.token), mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, [first.email])
        self.assertEqual(self.publish(solicitation.pk).status_code, 200)
        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual(SolicitationInvitation.objects.count(), 3)
        self.assertEqual(Notification.objects.filter(recipient=self.user).count(), 1)
        detail = self.client.get(f"{self.url}{solicitation.pk}/")
        self.assertNotIn("token", detail.data["invitations"][0])
        self.assertEqual(detail.data["invitations"][0]["delivery_status"], "SENT")

    def test_rfp_draft_can_be_edited_before_publishing(self):
        response = self.draft(kind="RFP", created_by=self.user.pk, status="PUBLISHED")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], "DRAFT")
        self.assertEqual(response.data["created_by"], self.officer.pk)
        detail = f"{self.url}{response.data['id']}/"
        response = self.client.patch(detail, {"instructions": "Provide a detailed proposal."}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["kind"], "RFP")
        self.assertEqual(self.publish(response.data["id"]).status_code, 200)

    def test_published_solicitation_cannot_be_changed_or_deleted(self):
        solicitation = self.published()
        url = f"{self.url}{solicitation.pk}/"
        self.assertEqual(self.client.patch(url, {"instructions": "Changed"}, format="json").status_code, 400)
        self.assertEqual(self.client.delete(url).status_code, 405)

    def test_draft_validates_kind_instructions_and_future_closing_date(self):
        for values in ({"kind": "OTHER"}, {"instructions": "  "}, {"closing_at": timezone.now().isoformat()}):
            with self.subTest(values=values):
                self.assertEqual(self.draft(**values).status_code, 400)

    def test_only_approved_unarchived_requests_are_eligible(self):
        for value in Requisition.Status.values:
            if value == Requisition.Status.APPROVED:
                continue
            self.requisition.status = value
            self.requisition.save(update_fields=["status"])
            self.assertEqual(self.draft().status_code, 400)
        self.requisition.status = Requisition.Status.APPROVED
        self.requisition.archived_at = timezone.now()
        self.requisition.save(update_fields=["status", "archived_at"])
        self.assertEqual(self.draft().status_code, 400)

    def test_duplicate_sourcing_and_single_source_are_mutually_exclusive(self):
        from .models import SingleSourcePurchase, Solicitation

        self.assertEqual(self.draft().status_code, 201)
        self.assertEqual(self.draft().status_code, 400)
        single_url = BASE + "single-source/"
        payload = {"requisition": self.requisition.pk, "supplier": self.suppliers[0].pk, "justification": "Only manufacturer."}
        self.assertEqual(self.client.post(single_url, payload, format="json").status_code, 400)
        Solicitation.objects.all().delete()
        SingleSourcePurchase.objects.create(requisition=self.requisition, supplier=self.suppliers[0], justification="Only manufacturer.", recorded_by=self.officer)
        self.assertEqual(self.draft().status_code, 400)

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_permissions_cannot_be_bypassed_by_open_access(self):
        for actor in (None, self.other_user):
            self.client.force_authenticate(actor)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.draft().status_code, 403)
        self.officer.is_active = False
        self.officer.save(update_fields=["is_active"])
        self.client.force_authenticate(self.officer)
        self.assertEqual(self.draft().status_code, 403)

    def test_requester_cannot_process_own_request_even_as_admin(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_authenticate(self.user)
        self.assertEqual(self.draft().status_code, 403)

    def test_publication_rechecks_request_eligibility(self):
        pk = self.draft().data["id"]
        self.requisition.archived_at = timezone.now()
        self.requisition.save(update_fields=["archived_at"])
        self.assertEqual(self.publish(pk).status_code, 400)

    def test_cannot_reassign_draft_to_another_requisition(self):
        pk = self.draft().data["id"]
        other = self.make_requisition()
        response = self.client.patch(f"{self.url}{pk}/", {"requisition": other.pk}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_requires_three_distinct_active_suppliers_for_private_rfq(self):
        from configuration.models import SystemSetting

        pk = self.draft().data["id"]
        ids = [item.pk for item in self.suppliers]
        for suppliers in ([], ids[:2], [ids[0]] * 3, [999999] * 3):
            self.assertEqual(self.publish(pk, suppliers).status_code, 400)
        self.suppliers[0].status = "SUSPENDED"
        self.suppliers[0].save(update_fields=["status"])
        self.assertEqual(self.publish(pk).status_code, 400)
        # The minimum is now always 3 suppliers (commit 2c592ce), so the old
        # administrator setting no longer lowers it.
        SystemSetting.objects.create(key="procurement.rfq_min_suppliers", label="Minimum suppliers", value="1", value_type="integer")
        self.assertEqual(self.client.get(f"{self.url}options/").data["minimum_suppliers"], 3)
        self.assertEqual(self.publish(pk, ids[1:2]).status_code, 400)
        self.suppliers[0].status = "ACTIVE"
        self.suppliers[0].save(update_fields=["status"])
        self.assertEqual(self.publish(pk, ids).status_code, 200)

    def test_publish_rechecks_expired_draft(self):
        from .models import Solicitation

        pk = self.draft().data["id"]
        Solicitation.objects.filter(pk=pk).update(closing_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.publish(pk).status_code, 400)

    def test_failed_email_is_recorded_and_retry_does_not_resend_successes(self):
        from django.core import mail

        with patch("requisitions.sourcing.send_mail", side_effect=RuntimeError("SMTP offline")):
            solicitation = self.published()
        self.assertEqual(solicitation.invitations.filter(delivery_status="FAILED").count(), 3)
        first = solicitation.invitations.first()
        first.delivery_status = "SENT"
        first.save(update_fields=["delivery_status"])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{self.url}{solicitation.pk}/retry-invitations/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 2)
        first.refresh_from_db()
        self.assertEqual(first.delivery_attempts, 1)
        self.assertEqual(solicitation.invitations.filter(delivery_status="SENT").count(), 3)

    def test_private_supplier_access_excludes_estimates_and_other_suppliers(self):
        solicitation = self.published()
        self.client.force_authenticate(None)
        response = self.client.get(self.supplier_url(solicitation))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["items"][0]["quantity"], 2)
        self.assertNotIn("estimated_unit_cost", response.data["items"][0])
        self.assertNotIn("invitations", response.data)
        self.assertNotIn("requester", response.data)
        self.assertNotIn("quotes", response.data)

    def test_unknown_tokens_and_draft_or_revoked_invitations_are_inaccessible(self):
        from uuid import uuid4
        from .models import Solicitation

        solicitation = self.published()
        url = self.supplier_url(solicitation)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(reverse("supplier-solicitation", args=[uuid4()])).status_code, 404)
        supplier = solicitation.invitations.first().supplier
        supplier.status = "SUSPENDED"
        supplier.save(update_fields=["status"])
        self.assertEqual(self.client.get(url).status_code, 404)
        supplier.status = "ACTIVE"
        supplier.save(update_fields=["status"])
        # A draft cannot normally have an invitation; simulate revoked publication.
        Solicitation.objects.filter(pk=solicitation.pk).update(status="DRAFT", published_at=None, published_by=None)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_supplier_can_submit_one_positive_quote_and_procurement_is_notified(self):
        from .models import SupplierQuote

        solicitation = self.published()
        self.client.force_authenticate(None)
        url = self.supplier_url(solicitation)
        data = {"amount": "95.00", "response": "Delivery within seven days.", "currency": "USD"}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["currency"], "UGX")
        self.assertEqual(self.client.post(url, data, format="json").status_code, 400)
        self.assertEqual(SupplierQuote.objects.count(), 1)
        self.assertTrue(Notification.objects.filter(recipient=self.officer, title="RFQ response received").exists())
        self.assertTrue(AuditLog.objects.filter(object_type="requisitions.SupplierQuote", action=AuditLog.Action.CREATE).exists())

    def test_quote_validation_and_exact_closing_boundary(self):
        solicitation = self.published()
        self.client.force_authenticate(None)
        url = self.supplier_url(solicitation)
        for data in ({"amount": "0", "response": "Quote"}, {"amount": "-1", "response": "Quote"}, {"amount": "1", "response": "  "}):
            self.assertEqual(self.client.post(url, data, format="json").status_code, 400)
        with patch("requisitions.sourcing.timezone.now", return_value=solicitation.closing_at):
            self.assertEqual(self.client.post(url, {"amount": "1", "response": "Quote"}, format="json").status_code, 400)
            self.assertEqual(self.client.get(url).data["effective_status"], "CLOSED")

    def test_quotes_are_only_reviewable_after_closing(self):
        solicitation = self.published()
        url = f"{self.url}{solicitation.pk}/quotes/"
        self.assertEqual(self.client.get(url).status_code, 403)
        with patch("django.utils.timezone.now", return_value=solicitation.closing_at):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)

    def test_sup_006_staff_quotes_view_returns_structured_fields(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from suppliers.models import SupplierAccount

        solicitation = self.published()
        invitation = solicitation.invitations.first()
        supplier = invitation.supplier
        supplier.status = "ACTIVE"
        supplier.save(update_fields=["status"])
        account_user = get_user_model().objects.create_user(
            username="structured-quote-supplier",
            email=supplier.email,
        )
        account_user.groups.add(Group.objects.get(name="Supplier"))
        SupplierAccount.objects.create(user=account_user, supplier=supplier)
        self.client.force_authenticate(account_user)
        quote_response = self.client.post(
            reverse("supplier-rfq-quote", args=[invitation.pk]),
            {
                "amount": "95.00",
                "response": "Structured response",
                "valid_until": (organisation_today() + timedelta(days=30)).isoformat(),
                "delivery_days": 7,
                "delivery_terms": "Door delivery",
                "payment_terms": "Net 30",
                "notes": "Freight included",
                "lines": [
                    {
                        "line_key": "requisition-item",
                        "quantity": 1,
                        "unit_price": "95.00",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(quote_response.status_code, 201, quote_response.data)
        attachment = self.client.post(
            reverse("supplier-rfq-quote-attachments", args=[invitation.pk]),
            {"file": SimpleUploadedFile("quote.pdf", b"%PDF-1.4")},
            format="multipart",
        )
        self.assertEqual(attachment.status_code, 201, attachment.data)
        self.client.force_authenticate(self.officer)
        with patch("django.utils.timezone.now", return_value=solicitation.closing_at):
            response = self.client.get(
                f"{self.url}{solicitation.pk}/quotes/"
            )
        self.assertEqual(response.status_code, 200, response.data)
        row = next(item for item in response.data["results"] if item["reference"] == quote_response.data["reference"])
        self.assertIn("lines", row)
        self.assertIn("valid_until", row)
        self.assertIn("delivery_days", row)
        self.assertIn("delivery_terms", row)
        self.assertIn("reference", row)
        self.assertIn("status", row)

    def test_publication_audit_failure_rolls_back_and_sends_nothing(self):
        from django.core import mail
        from .models import Solicitation, SolicitationInvitation

        pk = self.draft().data["id"]
        with self.captureOnCommitCallbacks(execute=True):
            with patch("requisitions.sourcing.record_audit", side_effect=RuntimeError("audit offline")):
                with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                    self.publish(pk)
        self.assertEqual(Solicitation.objects.get(pk=pk).status, "DRAFT")
        self.assertFalse(SolicitationInvitation.objects.exists())
        self.assertEqual(len(mail.outbox), 0)


@unittest.skipUnless(connection.vendor == "postgresql", "Verifies PostgreSQL solicitation locks.")
@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class SolicitationEarlyCloseTests(SolicitationSetup, RequisitionTestBase):
    def respond(self, solicitation, invitations):
        from .models import SupplierQuote
        for index, invitation in enumerate(invitations):
            SupplierQuote.objects.create(invitation=invitation, amount="95.00", response="Seven days.", reference=f"QUO-9{index}")

    def close(self, solicitation):
        return self.client.post(reverse("solicitation-close", args=[solicitation.pk]), format="json")

    def test_closes_once_every_invited_supplier_has_responded(self):
        from audit.models import AuditLog
        solicitation = self.published()
        self.assertFalse(self.client.get(f"{self.url}{solicitation.pk}/").data["can_close_early"])
        self.respond(solicitation, solicitation.invitations.all())
        self.assertTrue(self.client.get(f"{self.url}{solicitation.pk}/").data["can_close_early"])
        response = self.close(solicitation)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["can_close_early"])
        self.assertEqual(response.data["effective_status"], "CLOSED")
        solicitation.refresh_from_db()
        self.assertLessEqual(solicitation.closing_at, timezone.now())
        self.assertTrue(AuditLog.objects.filter(details__startswith="Closed early").exists())
        self.assertEqual(self.close(solicitation).status_code, 400)

    def test_refuses_while_a_supplier_has_not_responded(self):
        solicitation = self.published()
        invitations = list(solicitation.invitations.order_by("pk"))
        self.respond(solicitation, invitations[:2])
        response = self.close(solicitation)
        self.assertEqual(response.status_code, 400)
        self.assertIn(invitations[2].supplier.name, str(response.data["detail"]))
        self.assertEqual(solicitation.effective_status, "PUBLISHED")

    def test_open_invitations_keep_their_published_closing_time(self):
        from .models import Solicitation
        solicitation = self.published()
        Solicitation.objects.filter(pk=solicitation.pk).update(invitation_mode="OPEN")
        self.respond(solicitation, solicitation.invitations.all())
        self.assertEqual(self.close(solicitation).status_code, 400)

    def test_requester_cannot_close_their_own_request(self):
        solicitation = self.published()
        self.respond(solicitation, solicitation.invitations.all())
        self.client.force_authenticate(self.user)
        self.assertEqual(self.close(solicitation).status_code, 403)


class ConcurrentSolicitationTests(SolicitationSetup, APITransactionTestCase):
    def together(self, url, data, *, authenticated=True):
        barrier = Barrier(2)

        def send():
            close_old_connections()
            try:
                client = APIClient()
                if authenticated:
                    client.force_authenticate(User.objects.get(pk=self.officer.pk))
                barrier.wait(timeout=30)
                return client.post(url, data, format="json").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = [executor.submit(send) for _ in range(2)]
            return sorted(future.result(timeout=60) for future in pending)

    def test_concurrent_publication_sends_each_invitation_once(self):
        from django.core import mail
        from .models import SolicitationInvitation

        pk = self.draft().data["id"]
        result = self.together(f"{self.url}{pk}/publish/", {"suppliers": [item.pk for item in self.suppliers]})
        self.assertEqual(result, [200, 200])
        self.assertEqual(SolicitationInvitation.objects.count(), 3)
        self.assertEqual(len(mail.outbox), 3)

    def test_concurrent_supplier_responses_record_only_one_quote(self):
        from .models import Solicitation, SupplierQuote

        pk = self.draft().data["id"]
        response = self.client.post(f"{self.url}{pk}/publish/", {"suppliers": [item.pk for item in self.suppliers]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        solicitation = Solicitation.objects.get(pk=pk)
        result = self.together(self.supplier_url(solicitation), {"amount": "10", "response": "Supplier response."}, authenticated=False)
        self.assertEqual(result, [201, 400])
        self.assertEqual(SupplierQuote.objects.count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.officer, title="RFQ response received").count(), 1)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class SolicitationAwardTests(SolicitationSetup, APITransactionTestCase):
    def test_only_cfo_can_save_competitive_draft_award_in_autocommit(self):
        from configuration.models import RecordCodeSequence
        from .models import Award, BidEvaluation, Solicitation, SupplierQuote

        draft = self.draft()
        self.assertEqual(draft.status_code, 201, draft.data)
        solicitation_id = draft.data["id"]
        published = self.client.post(
            reverse("solicitation-publish", args=[solicitation_id]),
            {"suppliers": [supplier.pk for supplier in self.suppliers]},
            format="json",
        )
        self.assertEqual(published.status_code, 200, published.data)
        solicitation = Solicitation.objects.get(pk=solicitation_id)
        quote = SupplierQuote.objects.create(
            invitation=solicitation.invitations.first(),
            amount="95.00",
            response="Delivery within seven days.",
            reference="QUO-0001",
        )
        closed_at = timezone.now() - timedelta(minutes=1)
        Solicitation.objects.filter(pk=solicitation_id).update(
            published_at=closed_at - timedelta(days=1),
            closing_at=closed_at,
        )
        evaluation = BidEvaluation.objects.create(
            requisition=self.requisition,
            evaluated_by=self.officer,
            criteria="Price and delivery",
            score=95,
            recommendation=BidEvaluation.Recommendation.AWARD,
        )
        RecordCodeSequence.objects.update_or_create(prefix="AWD", defaults={"value": 7})

        self.assertTrue(connection.get_autocommit())
        cfo = make_user("award-cfo")
        cfo.groups.add(Group.objects.get_or_create(name="CFO")[0])
        self.client.force_authenticate(cfo)
        response = self.client.post(
            reverse("solicitation-award-list", args=[solicitation_id]),
            {
                "winning_quote": quote.pk,
                "bid_evaluation": evaluation.pk,
                "justification": "Best price and delivery terms.",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        award = Award.objects.get(pk=response.data["id"])
        self.assertEqual(award.status, Award.Status.DRAFT)
        self.assertEqual(award.reference, "AWD-0008")
        self.assertEqual(award.winning_quote_id, quote.pk)
        self.assertTrue(AuditLog.objects.filter(
            action=AuditLog.Action.CREATE,
            object_type="requisitions.Award",
            details="Award draft AWD-0008 created.",
        ).exists())


class SolicitationClarificationTests(SolicitationSetup, APITransactionTestCase):
    def test_procurement_officer_can_reply_in_autocommit(self):
        from .models import Solicitation, SolicitationClarification

        draft = self.draft()
        self.assertEqual(draft.status_code, 201, draft.data)
        solicitation = Solicitation.objects.get(pk=draft.data["id"])
        solicitation.status = Solicitation.Status.PUBLISHED
        solicitation.published_at = timezone.now()
        solicitation.published_by = self.officer
        solicitation.save(update_fields=["status", "published_at", "published_by"])
        supplier = self.suppliers[0]
        invitation = solicitation.invitations.create(supplier=supplier, email=supplier.email)
        supplier_user = make_user("clarification-supplier")
        clarification = SolicitationClarification.objects.create(
            solicitation=solicitation,
            supplier=supplier,
            invitation=invitation,
            question="Is delivery included?",
            asked_by=supplier_user,
        )

        self.assertTrue(connection.get_autocommit())
        response = self.client.patch(
            reverse("solicitation-clarification-respond", args=[solicitation.pk, clarification.pk]),
            {"answer": "Yes, include delivery in your quote."},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        clarification.refresh_from_db()
        self.assertEqual(clarification.answer, "Yes, include delivery in your quote.")
        self.assertEqual(clarification.answered_by_id, self.officer.pk)
        self.assertIsNotNone(clarification.published_at)
        self.assertTrue(Notification.objects.filter(
            recipient=supplier_user,
            title="RFQ clarification answered",
        ).exists())


class SingleSourcePurchaseTests(RequisitionTestBase):
    url = BASE + "single-source/"

    def setUp(self):
        super().setUp()
        from suppliers.models import Supplier

        self.officer = make_user("sourcingofficer")
        self.officer.groups.add(Group.objects.create(name="Procurement Officer"))
        self.supplier = Supplier.objects.create(name="Sole supplier", email="supplier@example.com")
        self.requisition = self.make_requisition()
        self.requisition.status = Requisition.Status.APPROVED
        self.requisition.save(update_fields=["status"])
        self.client.force_authenticate(self.officer)

    def create_purchase(self, **overrides):
        payload = {
            "requisition": self.requisition.pk, "supplier": self.supplier.pk,
            "justification": "  Manufacturer is the sole authorized provider.  ",
        }
        payload.update(overrides)
        return self.client.post(self.url, payload, format="json")

    def test_records_sourcing_without_changing_approvals(self):
        from .models import SingleSourcePurchase

        response = self.create_purchase(recorded_by=self.user.pk)
        self.assertEqual(response.status_code, 201, response.data)
        purchase = SingleSourcePurchase.objects.get()
        self.assertEqual(purchase.recorded_by, self.officer)
        self.assertEqual(purchase.justification, "Manufacturer is the sole authorized provider.")
        self.assertEqual(response.data["procurement_method"], "single_source")
        self.requisition.refresh_from_db()
        self.assertEqual(self.requisition.status, Requisition.Status.APPROVED)
        self.assertFalse(self.requisition.reviews.exists())
        self.assertTrue(AuditLog.objects.filter(
            object_type="requisitions.SingleSourcePurchase", action=AuditLog.Action.CREATE,
        ).exists())
        alert = Notification.objects.get(recipient=self.user)
        self.assertEqual(alert.related_id, str(self.requisition.pk))
        self.assertTrue(alert.deduplication_key)
        detail = self.client.get(f"{BASE}{self.requisition.pk}/")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["single_source_purchase"]["id"], purchase.pk)

    def test_duplicate_request_creates_no_extra_alert_or_audit(self):
        self.assertEqual(self.create_purchase().status_code, 201)
        self.assertEqual(self.create_purchase().status_code, 400)
        self.assertEqual(Notification.objects.filter(recipient=self.user).count(), 1)
        self.assertEqual(AuditLog.objects.filter(
            object_type="requisitions.SingleSourcePurchase", action=AuditLog.Action.CREATE,
        ).count(), 1)

    def test_all_nonapproved_states_are_rejected(self):
        for value in Requisition.Status.values:
            if value == Requisition.Status.APPROVED:
                continue
            with self.subTest(status=value):
                self.requisition.status = value
                self.requisition.save(update_fields=["status"])
                self.assertEqual(self.create_purchase().status_code, 400)

    def test_self_processing_is_forbidden_even_for_admin(self):
        self.client.force_authenticate(self.user)
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.assertEqual(self.create_purchase().status_code, 403)

    def test_inactive_and_suspended_suppliers_are_rejected(self):
        for value in ("INACTIVE", "SUSPENDED"):
            self.supplier.status = value
            self.supplier.save(update_fields=["status"])
            self.assertEqual(self.create_purchase().status_code, 400)

    def test_blank_justification_and_unknown_relations_are_rejected(self):
        for values in ({"justification": "  "}, {"supplier": 999999}, {"requisition": 999999}):
            with self.subTest(values=values):
                self.assertEqual(self.create_purchase(**values).status_code, 400)

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_role_permissions_apply_even_with_open_access(self):
        for actor in (None, self.other_user):
            self.client.force_authenticate(actor)
            self.assertEqual(self.create_purchase().status_code, 403)
            self.assertEqual(self.client.get(self.url).status_code, 403)
        self.officer.is_active = False
        self.officer.save(update_fields=["is_active"])
        self.client.force_authenticate(self.officer)
        self.assertEqual(self.create_purchase().status_code, 403)

    def test_list_detail_are_available_and_records_are_immutable(self):
        response = self.create_purchase()
        detail_url = f"{self.url}{response.data['id']}/"
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        for method in (self.client.patch, self.client.put, self.client.delete):
            self.assertEqual(method(detail_url, {}, format="json").status_code, 405)
        self.client.force_authenticate(self.other_user)
        self.assertEqual(self.client.get(detail_url).status_code, 403)

    def test_audit_failure_rolls_back_purchase_and_notification(self):
        from .models import SingleSourcePurchase

        with patch("requisitions.services.record_audit", side_effect=RuntimeError("audit offline")):
            with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                self.create_purchase()
        self.assertFalse(SingleSourcePurchase.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_notification_failure_rolls_back_purchase_and_audit(self):
        from .models import SingleSourcePurchase

        with patch("requisitions.services.notify_user", side_effect=RuntimeError("notification offline")):
            with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                self.create_purchase()
        self.assertFalse(SingleSourcePurchase.objects.exists())
        self.assertFalse(AuditLog.objects.filter(object_type="requisitions.SingleSourcePurchase").exists())


class CreateRequisitionTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        self.department.head = self.user
        self.department.save(update_fields=["head"])

    def test_create_goods_requisition(self):
        response = self.client.post(BASE, self.payload(), format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "DRAFT")
        self.assertEqual(response.data["requester"], self.user.id)
        self.assertEqual(len(response.data["items"]), 1)

    def test_required_date_is_saved_and_returned(self):
        response = self.client.post(BASE, self.payload(required_date='2027-02-10'), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['required_date'], '2027-02-10')
        self.assertEqual(self.client.get(f"{BASE}{response.data['id']}/").data['required_date'], '2027-02-10')

    def test_create_services_requisition(self):
        data = self.payload(
            request_type="services",
            items=[
                {
                    "catalogue_item": self.services_item.id,
                    "quantity": 1,
                    "estimated_unit_cost": "50.00",
                }
            ],
        )
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 201)

    def test_goods_requisition_rejects_services_item(self):
        data = self.payload(
            items=[{"catalogue_item": self.services_item.id, "quantity": 1}]
        )
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_rejects_inactive_catalogue_item(self):
        data = self.payload(
            items=[{"catalogue_item": self.inactive_item.id, "quantity": 1}]
        )
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_can_save_a_draft_without_items(self):
        response = self.client.post(BASE, self.payload(items=[]), format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "DRAFT")
        self.assertEqual(response.data["items"], [])

    def test_can_save_a_draft_with_the_items_field_left_out(self):
        data = self.payload()
        del data["items"]
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "DRAFT")

    def test_incomplete_draft_can_be_finished_and_submitted(self):
        response = self.client.post(BASE, self.payload(items=[]), format="json")
        requisition_id = response.data["id"]

        cannot_yet = self.client.post(f"{BASE}{requisition_id}/submit/")
        self.assertEqual(cannot_yet.status_code, 400)

        self.client.patch(
            f"{BASE}{requisition_id}/",
            {
                "items": [
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 2,
                        "estimated_unit_cost": "10.00",
                    }
                ]
            },
            format="json",
        )
        submitted = self.client.post(f"{BASE}{requisition_id}/submit/")
        self.assertEqual(submitted.status_code, 200)
        self.assertEqual(submitted.data["status"], "SUBMITTED")

    def test_rejects_zero_quantity(self):
        data = self.payload(
            items=[{"catalogue_item": self.goods_item.id, "quantity": 0}]
        )
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_rejects_invalid_request_type(self):
        response = self.client.post(
            BASE, self.payload(request_type="furniture"), format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_can_save_a_draft_without_a_department(self):
        data = self.payload()
        del data["department"]
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "DRAFT")
        self.assertIsNone(response.data["department"])
        self.assertIsNone(response.data["department_name"])

    def test_can_save_a_draft_with_a_null_department(self):
        response = self.client.post(
            BASE, self.payload(department=None), format="json"
        )
        self.assertEqual(response.status_code, 201)

    def test_can_save_a_draft_without_a_request_type(self):
        data = self.payload(items=[])
        del data["request_type"]
        response = self.client.post(BASE, data, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["request_type"], "")

    def test_missing_details_can_be_completed_and_submitted(self):
        data = self.payload(items=[])
        del data["department"]
        del data["request_type"]
        created = self.client.post(BASE, data, format="json")
        self.assertEqual(created.status_code, 201)
        requisition_id = created.data["id"]

        completed = self.client.patch(
            f"{BASE}{requisition_id}/",
            {
                "department": self.department.id,
                "request_type": "goods",
                "items": [
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 2,
                        "estimated_unit_cost": "10.00",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(completed.status_code, 200, completed.data)

        submitted = self.client.post(f"{BASE}{requisition_id}/submit/")
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(submitted.data["status"], "SUBMITTED")

    @requires_auth
    def test_requires_login(self):
        self.client.force_authenticate(None)
        response = self.client.post(BASE, self.payload(), format="json")
        self.assertIn(response.status_code, (401, 403))


class EstimatedCostTests(RequisitionTestBase):
    """DH-002: estimated costs on the items of a purchase request."""
    def setUp(self):
        super().setUp()
        self.department.head = self.user
        self.department.save(update_fields=["head"])


    def test_cost_is_saved_and_returned(self):
        response = self.client.post(
            BASE,
            self.payload(
                items=[
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 3,
                        "estimated_unit_cost": "12.50",
                    }
                ]
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        item = response.data["items"][0]
        self.assertEqual(Decimal(str(item["estimated_unit_cost"])), Decimal("12.50"))
        stored = RequisitionItem.objects.get(requisition_id=response.data["id"])
        self.assertEqual(stored.estimated_unit_cost, Decimal("12.50"))

    def test_draft_can_be_saved_without_a_cost(self):
        response = self.client.post(
            BASE,
            self.payload(
                items=[{"catalogue_item": self.goods_item.id, "quantity": 3}]
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(response.data["items"][0]["estimated_unit_cost"])

    def test_rejects_a_zero_cost(self):
        response = self.client.post(
            BASE,
            self.payload(
                items=[
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 1,
                        "estimated_unit_cost": "0",
                    }
                ]
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_rejects_a_negative_cost(self):
        response = self.client.post(
            BASE,
            self.payload(
                items=[
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 1,
                        "estimated_unit_cost": "-5.00",
                    }
                ]
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_submit_does_not_require_requester_prices(self):
        mine = self.make_requisition(with_cost=False)
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 200, response.data)
        mine.refresh_from_db()
        self.assertEqual(mine.status, Requisition.Status.SUBMITTED)
        self.assertIsNone(mine.items.get().estimated_unit_cost)

    def test_submit_works_once_the_cost_is_added(self):
        mine = self.make_requisition(with_cost=False)
        self.client.patch(
            f"{BASE}{mine.id}/",
            {
                "items": [
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 2,
                        "estimated_unit_cost": "10.00",
                    }
                ]
            },
            format="json",
        )
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "SUBMITTED")


class ListAndDetailTests(RequisitionTestBase):
    def test_list_returns_only_my_requisitions(self):
        mine = self.make_requisition()
        self.make_requisition(user=self.other_user)
        response = self.client.get(BASE)
        self.assertEqual(response.status_code, 200)
        results = response.data["results"]
        self.assertEqual([r["id"] for r in results], [mine.id])

    def test_cannot_see_someone_elses_requisition(self):
        theirs = self.make_requisition(user=self.other_user)
        response = self.client.get(f"{BASE}{theirs.id}/")
        self.assertEqual(response.status_code, 404)

    def test_get_my_requisition(self):
        mine = self.make_requisition()
        response = self.client.get(f"{BASE}{mine.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["title"], "Test request")

    def test_drafts_can_be_listed_with_the_status_filter(self):
        draft = self.make_requisition()
        submitted = self.make_requisition()
        submitted.status = Requisition.Status.SUBMITTED
        submitted.save()
        response = self.client.get(BASE, {"status": "DRAFT"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["id"] for r in response.data["results"]], [draft.id])

    def test_other_users_cannot_see_my_drafts(self):
        draft = self.make_requisition()
        self.client.force_authenticate(self.other_user)
        response = self.client.get(BASE, {"status": "DRAFT"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        detail = self.client.get(f"{BASE}{draft.id}/")
        self.assertEqual(detail.status_code, 404)


class UpdateAndDeleteTests(RequisitionTestBase):
    def test_patch_title_on_draft(self):
        mine = self.make_requisition()
        response = self.client.patch(
            f"{BASE}{mine.id}/", {"title": "New title"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        mine.refresh_from_db()
        self.assertEqual(mine.title, "New title")

    def test_patch_replaces_items(self):
        mine = self.make_requisition()
        response = self.client.patch(
            f"{BASE}{mine.id}/",
            {
                "items": [
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 9,
                        "estimated_unit_cost": "10.00",
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mine.items.count(), 1)
        self.assertEqual(mine.items.first().quantity, 9)

    def test_request_type_can_be_changed_while_a_draft(self):
        # DH-003: a draft saved before its type was decided can be completed.
        mine = self.make_requisition()
        response = self.client.patch(
            f"{BASE}{mine.id}/",
            {"request_type": "services", "items": []},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        mine.refresh_from_db()
        self.assertEqual(mine.request_type, "services")

    def test_changing_the_request_type_keeps_the_basket_matching(self):
        mine = self.make_requisition()
        response = self.client.patch(
            f"{BASE}{mine.id}/", {"request_type": "services"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("items", response.data)

    def test_cannot_patch_after_submit(self):
        mine = self.make_requisition()
        mine.status = Requisition.Status.SUBMITTED
        mine.save()
        response = self.client.patch(
            f"{BASE}{mine.id}/", {"title": "Late edit"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_delete_draft(self):
        mine = self.make_requisition()
        response = self.client.delete(f"{BASE}{mine.id}/")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Requisition.objects.filter(id=mine.id).exists())

    def test_cannot_delete_after_submit(self):
        mine = self.make_requisition()
        mine.status = Requisition.Status.SUBMITTED
        mine.save()
        response = self.client.delete(f"{BASE}{mine.id}/")
        self.assertEqual(response.status_code, 400)


class SubmitRequisitionTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        # Remove any seeded levels so the levels below are the only ones.
        ApprovalLevel.objects.all().delete()
        self.level_two = ApprovalLevel.objects.create(
            name="Finance", order=2, role="Finance"
        )
        self.level_one = ApprovalLevel.objects.create(
            name="Budget Holder", order=1, role="Budget Holder"
        )

    def test_submit_sends_to_first_approval_level(self):
        mine = self.make_requisition()
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "SUBMITTED")
        self.assertEqual(response.data["current_level"], self.level_one.id)
        self.assertEqual(response.data["current_level_name"], "Budget Holder")

    def test_submit_skips_inactive_levels(self):
        self.level_one.is_active = False
        self.level_one.save()
        mine = self.make_requisition()
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.data["current_level"], self.level_two.id)

    def test_submit_works_when_no_levels_exist(self):
        ApprovalLevel.objects.all().delete()
        mine = self.make_requisition()
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["current_level"])

    def test_submit_services_requisition(self):
        mine = Requisition.objects.create(
            requester=self.user,
            department=self.department,
            title="Cleaning contract",
            request_type=Requisition.RequestType.SERVICES,
        )
        RequisitionItem.objects.create(
            requisition=mine,
            catalogue_item=self.services_item,
            quantity=1,
            estimated_unit_cost=Decimal("50.00"),
        )
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "SUBMITTED")

    def test_cannot_submit_twice(self):
        mine = self.make_requisition()
        self.client.post(f"{BASE}{mine.id}/submit/")
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)

    def test_cannot_submit_without_items(self):
        mine = self.make_requisition(with_items=False)
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)

    def test_cannot_submit_without_a_department(self):
        mine = self.make_requisition()
        mine.department = None
        mine.save()
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("department", response.data)
        mine.refresh_from_db()
        self.assertEqual(mine.status, Requisition.Status.DRAFT)

    def test_cannot_submit_draft_with_retired_item(self):
        mine = self.make_requisition()
        self.goods_item.is_active = False
        self.goods_item.save()
        response = self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)
        mine.refresh_from_db()
        self.assertEqual(mine.status, Requisition.Status.DRAFT)

    def test_cannot_submit_someone_elses_requisition(self):
        theirs = self.make_requisition(user=self.other_user)
        response = self.client.post(f"{BASE}{theirs.id}/submit/")
        self.assertEqual(response.status_code, 404)


class EmergencyTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        self.department.head = self.user
        self.department.save(update_fields=["head"])

    def test_emergency_requires_justification(self):
        response = self.client.post(
            BASE, self.payload(is_emergency=True), format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("emergency_justification", response.data)

    def test_emergency_with_justification_is_created(self):
        response = self.client.post(
            BASE,
            self.payload(
                is_emergency=True, emergency_justification="Generator broke"
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["is_emergency"])


class AuditTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        self.department.head = self.user
        self.department.save(update_fields=["head"])

    def audit_count(self):
        return AuditLog.objects.filter(
            object_type="requisitions.Requisition"
        ).count()

    def test_create_is_audited(self):
        self.client.post(BASE, self.payload(), format="json")
        self.assertEqual(self.audit_count(), 1)

    def test_update_is_audited(self):
        mine = self.make_requisition()
        self.client.patch(f"{BASE}{mine.id}/", {"title": "Changed"}, format="json")
        self.assertEqual(self.audit_count(), 1)

    def test_submit_is_audited(self):
        mine = self.make_requisition()
        self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(self.audit_count(), 1)

    def test_delete_is_audited(self):
        mine = self.make_requisition()
        self.client.delete(f"{BASE}{mine.id}/")
        self.assertEqual(self.audit_count(), 1)


class NotificationTests(RequisitionTestBase):
    def test_submit_notifies_requester(self):
        mine = self.make_requisition()
        self.client.post(f"{BASE}{mine.id}/submit/")
        notifications = Notification.objects.filter(recipient=self.user)
        self.assertEqual(notifications.count(), 1)
        self.assertEqual(
            notifications.first().related_type, "requisitions.Requisition"
        )
        self.assertEqual(notifications.first().related_id, str(mine.id))

    def test_failed_submit_sends_no_notification(self):
        mine = self.make_requisition(with_items=False)
        self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(Notification.objects.count(), 0)


class ApproverRoutingTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        # Remove any seeded levels so the level below are the only ones.
        ApprovalLevel.objects.all().delete()
        ApprovalLevel.objects.create(
            name="Budget Holder", order=1, role="Budget Holder"
        )
        self.admin = make_user("admin")
        self.admin.is_staff = True
        self.admin.save()

    def approval_requests_for(self, user):
        return Notification.objects.filter(
            recipient=user, event="approval_request"
        )

    def test_department_head_is_notified(self):
        mine = self.make_requisition()
        self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(self.approval_requests_for(self.head).count(), 1)
        self.assertEqual(self.approval_requests_for(self.admin).count(), 0)

    def test_head_cannot_approve_own_requisition(self):
        self.client.force_authenticate(self.head)
        mine = self.make_requisition(user=self.head)
        self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(self.approval_requests_for(self.head).count(), 0)
        self.assertEqual(self.approval_requests_for(self.admin).count(), 1)

    def test_no_head_falls_back_to_admin(self):
        self.department.head = None
        self.department.save()
        mine = self.make_requisition()
        self.client.post(f"{BASE}{mine.id}/submit/")
        self.assertEqual(self.approval_requests_for(self.admin).count(), 1)


class EmergencyRequisitionTests(APITestCase):
    """REQ-05: emergency requisition escalation."""

    @classmethod
    def setUpTestData(cls):
        call_command("seed_procurement_config")
        finance_group = Group.objects.create(name="Finance")
        Group.objects.create(name="Procurement Manager")
        cls.requester = User.objects.create_user(
            username="requester", password="pass12345"
        )
        cls.other = User.objects.create_user(
            username="other-user", password="pass12345"
        )
        cls.admin = User.objects.create_user(
            username="req-admin", password="pass12345", is_staff=True
        )
        cls.finance = User.objects.create_user(
            username="finance-officer", password="pass12345"
        )
        cls.finance.groups.add(finance_group)

        cls.department = Department.objects.create(
            name="Theatres", code="THTR", head=cls.requester
        )
        cls.goods_item = CatalogueItem.objects.create(
            name="Generator fuel", type=CatalogueItem.ItemType.GOODS
        )

    def _create(self, **overrides):
        payload = {
            "title": "Generator fuel",
            "department": self.department.pk,
            "request_type": "goods",
            "items": [
                {
                    "catalogue_item": self.goods_item.pk,
                    "quantity": 1,
                    "estimated_unit_cost": "10.00",
                }
            ],
        }
        payload.update(overrides)
        self.client.force_authenticate(self.requester)
        return self.client.post(reverse("requisition-list"), payload, format="json")

    # ------------------------------------------------------------- AC 1
    def test_deadline_automatically_selects_emergency_route_on_submission(self):
        from datetime import timedelta
        from configuration.models import SystemSetting
        SystemSetting.objects.create(key='emergency_deadline_days', label='Emergency days', value='5', value_type='integer')
        needed = organisation_today() + timedelta(days=5)
        created = self._create(required_date=needed.isoformat(), emergency_justification='Urgent repair is needed.')
        self.assertEqual(created.status_code, 201, created.data)
        result = self.client.post(reverse('requisition-submit', args=[created.data['id']]), format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(result.data['is_emergency'])
        self.assertEqual(result.data['required_date'], needed.isoformat())
        self.assertTrue(Requisition.objects.get(pk=created.data['id']).workflow_route.is_emergency_path)

    def test_emergency_without_justification_is_rejected_on_create(self):
        response = self._create(is_emergency=True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("emergency_justification", response.data)

    def test_emergency_with_blank_justification_is_rejected_on_create(self):
        response = self._create(is_emergency=True, emergency_justification="   ")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("emergency_justification", response.data)

    # ------------------------------------------------------------- AC 3
    def test_emergency_with_justification_routes_to_expedited_path(self):
        response = self._create(
            is_emergency=True,
            emergency_justification="Operating theatre has no power.",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(response.data["is_emergency"])
        self.assertEqual(
            response.data["emergency_justification"],
            "Operating theatre has no power.",
        )

        requisition = Requisition.objects.get(pk=response.data["id"])
        submit = self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertEqual(submit.status_code, status.HTTP_200_OK, submit.data)
        self.assertEqual(submit.data["status"], Requisition.Status.SUBMITTED)

        requisition.refresh_from_db()
        self.assertIsNotNone(requisition.workflow_route)
        self.assertTrue(requisition.workflow_route.is_emergency_path)
        self.assertIsNotNone(requisition.submitted_at)

    # ------------------------------------------------------------- AC 2
    def test_emergency_submit_without_justification_is_blocked(self):
        requisition = Requisition.objects.create(
            requester=self.requester,
            department=self.department,
            title="Emergency water",
            request_type=Requisition.RequestType.SERVICES,
            is_emergency=True,
            emergency_justification="",
        )
        self.client.force_authenticate(self.requester)
        response = self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("emergency_justification", response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.DRAFT)

    # ------------------------------------------------------------- AC 4
    def test_approvers_see_emergency_marking_and_justification(self):
        response = self._create(
            is_emergency=True,
            emergency_justification="Critical medical stock-out.",
        )
        requisition = Requisition.objects.get(pk=response.data["id"])
        self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )

        self.client.force_authenticate(self.finance)
        detail = self.client.get(
            reverse("requisition-detail", args=[requisition.pk])
        )
        self.assertEqual(detail.status_code, status.HTTP_200_OK, detail.data)
        self.assertTrue(detail.data["is_emergency"])
        self.assertEqual(
            detail.data["emergency_justification"], "Critical medical stock-out."
        )
        self.assertTrue(
            Requisition.objects.get(pk=requisition.pk)
            .workflow_route.is_emergency_path
        )

    # ------------------------------------------------------- permissions
    def test_general_user_can_raise_and_list_own_requisitions(self):
        self._create(is_emergency=False)
        Requisition.objects.create(
            requester=self.other,
            department=self.department,
            title="Someone else's",
            request_type=Requisition.RequestType.GOODS,
        )
        self.client.force_authenticate(self.requester)
        response = self.client.get(reverse("requisition-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["title"], "Generator fuel")

    def test_general_user_cannot_access_another_users_requisition(self):
        foreign = Requisition.objects.create(
            requester=self.other,
            department=self.department,
            title="Private",
            request_type=Requisition.RequestType.GOODS,
        )
        self.client.force_authenticate(self.requester)
        response = self.client.get(
            reverse("requisition-detail", args=[foreign.pk])
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @requires_auth
    def test_anonymous_cannot_create_requisition(self):
        response = self.client.post(
            reverse("requisition-list"),
            {
                "title": "Anonymous",
                "department": self.department.pk,
                "request_type": "goods",
                "items": [{"catalogue_item": self.goods_item.pk, "quantity": 1}],
            },
            format="json",
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )

    # ---------------------------------------------------- notifications
    def test_emergency_submission_alerts_route_approvers(self):
        response = self._create(
            is_emergency=True,
            emergency_justification="Urgent repair needed.",
        )
        requisition = Requisition.objects.get(pk=response.data["id"])
        self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                event=NotificationEvent.APPROVAL_REQUEST,
            ).exists()
        )

    def test_emergency_submission_falls_back_to_staff_when_no_approvers(self):
        Group.objects.get(name="Finance").user_set.clear()
        response = self._create(
            is_emergency=True,
            emergency_justification="Urgent repair needed.",
        )
        requisition = Requisition.objects.get(pk=response.data["id"])
        self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                event=NotificationEvent.APPROVAL_REQUEST,
            ).exists()
        )

    # ------------------------------------------------------------ audit
    def test_emergency_flag_and_routing_are_audited(self):
        response = self._create(
            is_emergency=True,
            emergency_justification="Audit trail check.",
        )
        requisition = Requisition.objects.get(pk=response.data["id"])
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(requisition.pk),
                changes__is_emergency__isnull=False,
            ).exists()
        )
        self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(requisition.pk),
                details__icontains="expedited",
            ).exists()
        )

    # ------------------------------------------------------- non-emergency
    def test_standard_requisition_routes_to_non_emergency_route(self):
        response = self._create(is_emergency=False)
        requisition = Requisition.objects.get(pk=response.data["id"])
        self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        requisition.refresh_from_db()
        self.assertIsNotNone(requisition.workflow_route)
        self.assertFalse(requisition.workflow_route.is_emergency_path)


class ApprovalDecisionTests(RequisitionTestBase):
    """Approve / reject / receive decisions driving the workflow pipeline."""

    def setUp(self):
        super().setUp()
        ApprovalLevel.objects.all().delete()
        self.level_one = ApprovalLevel.objects.create(
            name="Department Head", order=1, role="Approver"
        )
        self.level_two = ApprovalLevel.objects.create(
            name="Finance", order=2, role="Finance"
        )
        self.head.groups.add(Group.objects.get_or_create(name="Budget Holder")[0])
        self.admin = make_user("admin")
        self.admin.is_staff = True
        self.admin.save()
        today = organisation_today()
        self.year = FinancialYear.objects.create(
            name="Approval test year",
            start_date=today.replace(month=1, day=1),
            end_date=today.replace(month=12, day=31),
        )
        center = CostCenter.objects.create(
            name="Approval test allocation", code="APPROVAL-TEST",
            department=self.department, owner=self.head,
        )
        BudgetAllocation.objects.create(
            cost_center=center, financial_year=self.year, amount="1000.00"
        )

    def submit(self, requisition=None):
        requisition = requisition or self.make_requisition()
        self.client.force_authenticate(self.user)
        response = self.client.post(
            f"{BASE}{requisition.pk}/submit/", format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return requisition

    def approve(self, requisition, as_user):
        self.client.force_authenticate(as_user)
        validation = self.validate_budget_if_finance(requisition, as_user)
        if validation is not None:
            return validation
        return self.client.post(f"{BASE}{requisition.pk}/approve/", format="json")

    def reject(self, requisition, as_user, **payload):
        self.client.force_authenticate(as_user)
        return self.client.post(
            f"{BASE}{requisition.pk}/reject/", payload, format="json"
        )

    # -------------------------------------------------------------- approve
    def test_approval_advances_to_the_next_level(self):
        requisition = self.submit()
        response = self.approve(requisition, self.head)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level, self.level_two)
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.head,
                event=NotificationEvent.APPROVAL_REQUEST,
            ).count(),
            1,
        )
        stage_notification = Notification.objects.get(
            recipient=self.user,
            title="Approval stage updated",
            related_id=str(requisition.pk),
        )
        self.assertIn(self.level_one.name, stage_notification.message)
        self.assertIn(self.level_two.name, stage_notification.message)

    def test_final_approval_marks_the_requisition_approved(self):
        requisition = self.submit()
        self.approve(requisition, self.head)
        response = self.approve(requisition, self.admin)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.APPROVED)
        self.assertIsNone(requisition.current_level)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.user, title="Requisition approved"
            ).exists()
        )

    def test_administrator_cannot_bypass_the_assigned_department_head(self):
        requisition = self.submit()
        response = self.approve(requisition, self.admin)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level, self.level_one)

    # ------------------------------------------- approval authority (DH-005)
    def set_limit(self, level, max_amount, min_amount="0", **extra):
        """Configure an approval rule (the admin approval matrix) for a level."""
        return ApprovalRule.objects.create(
            name=f"{level.name} band",
            level=level,
            min_amount=Decimal(min_amount),
            max_amount=None if max_amount is None else Decimal(max_amount),
            **extra,
        )

    def test_approver_limit_does_not_skip_finance(self):
        # The requisition totals 20.00 (2 x 10.00).
        self.set_limit(self.level_one, "100.00")
        requisition = self.submit()

        response = self.approve(requisition, self.head)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level, self.level_two)

    def test_approval_exactly_at_the_limit_still_continues_to_finance(self):
        self.set_limit(self.level_one, "20.00")
        requisition = self.submit()

        self.approve(requisition, self.head)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level, self.level_two)

    def test_approval_over_the_limit_moves_to_the_next_level(self):
        self.set_limit(self.level_one, "19.99")
        requisition = self.submit()

        response = self.approve(requisition, self.head)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level, self.level_two)

    def test_a_level_without_a_rule_never_finishes_early(self):
        requisition = self.submit()

        self.approve(requisition, self.head)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level, self.level_two)

    def test_approver_rule_without_upper_limit_does_not_skip_finance(self):
        self.set_limit(self.level_one, None, min_amount="10.00")
        requisition = self.submit()

        self.approve(requisition, self.head)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level, self.level_two)

    def test_a_rule_whose_band_starts_above_the_total_does_not_apply(self):
        self.set_limit(self.level_one, "100.00", min_amount="50.00")
        requisition = self.submit()

        self.approve(requisition, self.head)

        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level, self.level_two)

    def test_an_inactive_rule_is_ignored(self):
        self.set_limit(self.level_one, "100.00", is_active=False)
        requisition = self.submit()

        self.approve(requisition, self.head)

        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level, self.level_two)

    def test_a_rule_of_another_level_is_ignored(self):
        self.set_limit(self.level_two, "100.00")
        requisition = self.submit()

        self.approve(requisition, self.head)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level, self.level_two)

    def test_a_rule_for_a_procurement_method_is_ignored(self):
        self.set_limit(self.level_one, "100.00", procurement_method="rfq")
        requisition = self.submit()

        self.approve(requisition, self.head)

        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level, self.level_two)

    def test_changing_the_limit_does_not_skip_finance(self):
        rule = self.set_limit(self.level_one, "100.00")
        first = self.submit()
        self.approve(first, self.head)
        first.refresh_from_db()
        self.assertEqual(first.status, Requisition.Status.SUBMITTED)
        self.assertEqual(first.current_level, self.level_two)

        rule.max_amount = Decimal("5.00")
        rule.save()
        second = self.submit(self.make_requisition())
        self.approve(second, self.head)
        second.refresh_from_db()
        self.assertEqual(second.current_level, self.level_two)

    def test_approval_within_the_limit_is_recorded_in_the_history(self):
        self.set_limit(self.level_one, "100.00")
        requisition = self.submit()
        self.approve(requisition, self.head)

        review = RequisitionReview.objects.get(requisition=requisition)
        self.assertEqual(review.decision, RequisitionReview.Decision.APPROVED)
        self.assertEqual(review.level, self.level_one)
        self.assertEqual(review.reviewer, self.head)

        self.client.force_authenticate(self.user)
        history = self.client.get(f"{BASE}{requisition.pk}/approval-history/")
        self.assertEqual(history.status_code, status.HTTP_200_OK)
        self.assertEqual(len(history.data["history"]), 1)
        self.assertEqual(history.data["history"][0]["stage"], self.level_one.name)

    def test_request_approved_within_the_limit_can_be_received(self):
        self.set_limit(self.level_one, "100.00")
        requisition = self.submit()
        self.approve(requisition, self.head)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level, self.level_two)
        self.approve(requisition, self.admin)

        self.client.force_authenticate(self.admin)
        response = self.client.post(f"{BASE}{requisition.pk}/receive/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    # ---------------------------------------- approval tracking (DH-009)
    def history(self, requisition, as_user=None):
        self.client.force_authenticate(as_user or self.user)
        response = self.client.get(f"{BASE}{requisition.pk}/approval-history/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response

    def states(self, response):
        return [(stage["name"], stage["state"]) for stage in response.data["stages"]]

    def test_stages_show_the_whole_workflow_while_a_request_is_waiting(self):
        requisition = self.submit()
        response = self.history(requisition)
        self.assertEqual(
            self.states(response),
            [("Department Head", "current"), ("Finance", "upcoming")],
        )
        first = response.data["stages"][0]
        self.assertEqual(first["order"], 1)
        self.assertEqual(first["role"], "Approver")
        self.assertIsNone(first["approver"])
        self.assertIsNone(first["acted_at"])
        self.assertEqual(response.data["current_stage"], "Department Head")

    def test_stages_move_on_after_an_approval(self):
        requisition = self.submit()
        self.approve(requisition, self.head)
        response = self.history(requisition)
        self.assertEqual(
            self.states(response),
            [("Department Head", "completed"), ("Finance", "current")],
        )
        first = response.data["stages"][0]
        self.assertEqual(first["approver_id"], self.head.pk)
        self.assertIsNotNone(first["acted_at"])
        self.assertEqual(response.data["current_stage"], "Finance")

    def test_every_stage_is_completed_after_the_final_approval(self):
        requisition = self.submit()
        self.approve(requisition, self.head)
        self.approve(requisition, self.admin)
        response = self.history(requisition)
        self.assertEqual(
            self.states(response),
            [("Department Head", "completed"), ("Finance", "completed")],
        )
        self.assertIsNone(response.data["current_stage"])

    def test_finance_remains_required_after_approver_approval(self):
        self.set_limit(self.level_one, "100.00")
        requisition = self.submit()
        self.approve(requisition, self.head)
        response = self.history(requisition)
        self.assertEqual(
            self.states(response),
            [("Department Head", "completed"), ("Finance", "current")],
        )

    def test_a_rejection_is_shown_on_its_stage_with_the_reason(self):
        requisition = self.submit()
        self.reject(requisition, self.head, reason="No funding code.")
        response = self.history(requisition)
        self.assertEqual(
            self.states(response),
            [("Department Head", "rejected"), ("Finance", "not_reached")],
        )
        first = response.data["stages"][0]
        self.assertEqual(first["comment"], "No funding code.")
        self.assertEqual(first["approver_id"], self.head.pk)

    def test_a_resubmitted_request_starts_the_stages_over(self):
        requisition = self.submit()
        self.approve(requisition, self.head)

        self.client.force_authenticate(self.head)
        returned = self.client.post(
            f"{BASE}{requisition.pk}/return/",
            {"reason": "Correct the quantities."},
            format="json",
        )
        self.assertEqual(returned.status_code, status.HTTP_200_OK, returned.data)

        self.client.force_authenticate(self.user)
        resubmit = self.client.post(f"{BASE}{requisition.pk}/submit/", format="json")
        self.assertEqual(resubmit.status_code, status.HTTP_200_OK, resubmit.data)

        response = self.history(requisition)
        self.assertEqual(
            self.states(response),
            [("Department Head", "current"), ("Finance", "upcoming")],
        )
        # The earlier decision stays in the history of the request.
        self.assertEqual(len(response.data["history"]), 2)

    def test_a_request_that_was_never_submitted_has_only_upcoming_stages(self):
        draft = self.make_requisition()
        response = self.history(draft)
        self.assertEqual(
            self.states(response),
            [("Department Head", "upcoming"), ("Finance", "upcoming")],
        )

    def test_inactive_stages_are_left_out(self):
        self.level_two.is_active = False
        self.level_two.save()
        requisition = self.submit()
        response = self.history(requisition)
        self.assertEqual(self.states(response), [("Department Head", "current")])

    def test_approval_history_keeps_its_entries_next_to_the_stages(self):
        requisition = self.submit()
        self.approve(requisition, self.head)
        response = self.history(requisition)
        self.assertEqual(len(response.data["history"]), 1)
        self.assertEqual(response.data["history"][0]["stage"], "Department Head")

    def test_non_approver_cannot_approve(self):
        requisition = self.submit()
        response = self.approve(requisition, self.other_user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_only_submitted_requisitions_can_be_approved(self):
        draft = self.make_requisition()
        response = self.approve(draft, self.user)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        draft.refresh_from_db()
        self.assertEqual(draft.status, Requisition.Status.DRAFT)

    def test_approval_is_audited(self):
        requisition = self.submit()
        self.approve(requisition, self.head)
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(requisition.pk),
                details__icontains="approved",
            ).exists()
        )

    def test_tracking_shows_the_current_stage_and_pending_approver(self):
        requisition = self.submit()

        response = self.client.get(f"{BASE}{requisition.pk}/tracking/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["current_level"], self.level_one.pk)
        self.assertEqual(response.data["current_level_name"], self.level_one.name)
        self.assertEqual(
            response.data["pending_approvers"],
            [{"id": self.head.pk, "name": self.head.get_username()}],
        )

    def test_approval_history_uses_audit_records_in_stage_order(self):
        requisition = self.submit()
        first_approval = self.approve(requisition, self.head)
        second_approval = self.approve(requisition, self.admin)
        self.assertEqual(first_approval.status_code, status.HTTP_200_OK)
        self.assertEqual(second_approval.status_code, status.HTTP_200_OK)

        self.client.force_authenticate(self.user)
        response = self.client.get(f"{BASE}{requisition.pk}/approval-history/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["current_stage"], None)
        self.assertEqual(
            [entry["action"] for entry in response.data["history"]],
            [AuditLog.Action.APPROVE, AuditLog.Action.APPROVE],
        )
        self.assertEqual(
            [entry["stage"] for entry in response.data["history"]],
            [self.level_one.name, self.level_two.name],
        )
        self.assertEqual(
            [entry["approver_id"] for entry in response.data["history"]],
            [self.head.pk, self.admin.pk],
        )
        self.assertTrue(all(entry["timestamp"] for entry in response.data["history"]))

    def test_approval_history_records_rejections_and_returns(self):
        rejected = self.submit()
        self.reject(rejected, self.head, reason="Add a missing quotation.")

        returned = self.submit()
        self.client.force_authenticate(self.head)
        return_response = self.client.post(
            f"{BASE}{returned.pk}/return/",
            {"reason": "Correct the budget code."},
            format="json",
        )
        self.assertEqual(return_response.status_code, status.HTTP_200_OK)

        self.client.force_authenticate(self.user)
        rejected_history = self.client.get(
            f"{BASE}{rejected.pk}/approval-history/"
        )
        returned_history = self.client.get(
            f"{BASE}{returned.pk}/approval-history/"
        )
        self.assertEqual(
            rejected_history.data["history"][0]["action"], AuditLog.Action.REJECT
        )
        self.assertEqual(
            rejected_history.data["history"][0]["stage"], self.level_one.name
        )
        self.assertEqual(
            returned_history.data["history"][0]["action"], AuditLog.Action.RETURN
        )
        self.assertEqual(
            returned_history.data["history"][0]["stage"], self.level_one.name
        )

    def test_requester_and_admin_can_view_history_but_other_users_cannot(self):
        requisition = self.submit()
        self.client.force_authenticate(self.other_user)
        forbidden = self.client.get(f"{BASE}{requisition.pk}/approval-history/")
        self.assertEqual(forbidden.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(self.admin)
        allowed = self.client.get(f"{BASE}{requisition.pk}/approval-history/")
        self.assertEqual(allowed.status_code, status.HTTP_200_OK)

    # -------------------------------------------------------------- reject
    def test_rejection_marks_the_requisition_rejected(self):
        requisition = self.submit()
        response = self.reject(requisition, self.head, reason="Quotes missing.")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["status"], "REJECTED")
        self.assertEqual(response.data["status_display"], "Rejected")
        self.assertEqual(response.data["rejection_reason"], "Quotes missing.")

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.REJECTED)
        self.assertIsNone(requisition.current_level)
        self.assertEqual(requisition.rejection_reason, "Quotes missing.")
        self.assertIsNotNone(requisition.rejected_at)
        notification = Notification.objects.filter(
            recipient=self.user, title="Requisition rejected"
        ).latest("created_at")
        self.assertIn("Quotes missing.", notification.message)
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(requisition.pk),
                details__icontains="rejected",
            ).exists()
        )

    def test_rejection_requires_a_reason(self):
        requisition = self.submit()
        response = self.reject(requisition, self.head)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("reason", response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

    def test_rejection_rejects_a_blank_reason(self):
        requisition = self.submit()
        response = self.reject(requisition, self.head, reason="   ")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("reason", response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

    def test_rejected_requisition_cannot_be_approved_or_rejected_again(self):
        requisition = self.submit()
        self.reject(requisition, self.head, reason="No funding code.")

        approve = self.approve(requisition, self.head)
        self.assertEqual(approve.status_code, status.HTTP_400_BAD_REQUEST)
        again = self.reject(requisition, self.head, reason="Once more.")
        self.assertEqual(again.status_code, status.HTTP_400_BAD_REQUEST)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.REJECTED)

    def test_rejected_requisition_is_final(self):
        requisition = self.submit()
        self.reject(requisition, self.head, reason="Add more detail.")

        self.client.force_authenticate(self.user)
        patch = self.client.patch(
            f"{BASE}{requisition.pk}/", {"title": "Revised title"}, format="json"
        )
        self.assertEqual(patch.status_code, status.HTTP_400_BAD_REQUEST)
        resubmit = self.client.post(
            f"{BASE}{requisition.pk}/submit/", format="json"
        )
        self.assertEqual(resubmit.status_code, status.HTTP_400_BAD_REQUEST)
        delete = self.client.delete(f"{BASE}{requisition.pk}/")
        self.assertEqual(delete.status_code, status.HTTP_400_BAD_REQUEST)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.REJECTED)
        self.assertEqual(requisition.title, "Test request")

    def test_non_approver_cannot_reject(self):
        requisition = self.submit()
        response = self.reject(requisition, self.other_user, reason="Nope.")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    # ------------------------------------------------------------- receive
    def test_receive_requires_an_approved_requisition(self):
        requisition = self.submit()
        self.client.force_authenticate(self.admin)
        response = self.client.post(f"{BASE}{requisition.pk}/receive/", format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_administrator_receives_an_approved_requisition(self):
        requisition = self.submit()
        self.approve(requisition, self.head)
        self.approve(requisition, self.admin)

        self.client.force_authenticate(self.admin)
        response = self.client.post(f"{BASE}{requisition.pk}/receive/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.RECEIVED)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.user, title="Requisition received"
            ).exists()
        )

    @requires_auth
    def test_receive_is_restricted_to_administrators(self):
        requisition = self.submit()
        self.approve(requisition, self.head)
        self.approve(requisition, self.head)

        self.client.force_authenticate(self.head)
        response = self.client.post(f"{BASE}{requisition.pk}/receive/", format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class ReturnForRevisionTests(RequisitionTestBase):
    """Returning a requisition for revision (DH-006)."""

    def setUp(self):
        super().setUp()
        ApprovalLevel.objects.all().delete()
        self.level_one = ApprovalLevel.objects.create(
            name="Department Head", order=1, role="Approver"
        )
        self.admin = make_user("admin")
        self.admin.is_staff = True
        self.admin.save()

        self.other_department = Department.objects.create(
            name="Mathematics", code="MAT", head=make_user("otherhead")
        )

    def submit(self, requisition=None, as_user=None):
        requisition = requisition or self.make_requisition()
        self.client.force_authenticate(as_user or self.user)
        response = self.client.post(
            f"{BASE}{requisition.pk}/submit/", format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return requisition

    def return_for_revision(self, requisition, as_user, **payload):
        self.client.force_authenticate(as_user)
        return self.client.post(
            f"{BASE}{requisition.pk}/return/", payload, format="json"
        )

    # --------------------------------------------------------- the reason
    def test_return_requires_a_reason(self):
        requisition = self.submit()
        response = self.return_for_revision(requisition, self.head)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("reason", response.data)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

    def test_return_rejects_a_blank_reason(self):
        requisition = self.submit()
        response = self.return_for_revision(requisition, self.head, reason="   ")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("reason", response.data)

    # -------------------------------------------------------- permissions
    def test_department_head_can_return_a_requisition(self):
        requisition = self.submit()
        response = self.return_for_revision(
            requisition, self.head, reason="Correct the quantities."
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_non_head_cannot_return_a_requisition(self):
        requisition = self.submit()
        response = self.return_for_revision(
            requisition, self.other_user, reason="Nope."
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_head_of_another_department_cannot_return_a_requisition(self):
        requisition = self.submit()
        response = self.return_for_revision(
            requisition, self.other_department.head, reason="Nope."
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_head_cannot_return_their_own_requisition(self):
        requisition = self.submit(
            self.make_requisition(user=self.head), as_user=self.head
        )
        response = self.return_for_revision(
            requisition, self.head, reason="Nope."
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_administrator_cannot_return_a_requisition(self):
        # Only the Department Head of the requisition's own department may
        # send a request back for revision (DH-006).
        requisition = self.submit()
        response = self.return_for_revision(
            requisition, self.admin, reason="Nope."
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    # ----------------------------------------------------- status changes
    def test_return_moves_the_requisition_to_returned_for_revision(self):
        requisition = self.submit()
        response = self.return_for_revision(
            requisition, self.head, reason="Correct the quantities."
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["status"], "RETURNED_FOR_REVISION")
        self.assertEqual(
            response.data["status_display"], "Returned for Revision"
        )
        self.assertEqual(response.data["return_reason"], "Correct the quantities.")

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.RETURNED_FOR_REVISION)
        self.assertEqual(requisition.return_reason, "Correct the quantities.")
        self.assertIsNotNone(requisition.returned_at)
        self.assertIsNone(requisition.current_level)
        self.assertIsNone(requisition.submitted_at)

    def test_only_submitted_requisitions_can_be_returned(self):
        # The status is checked before the permission, so the owner sees the
        # "not pending" answer; everyone else cannot see the draft at all.
        draft = self.make_requisition()
        response = self.return_for_revision(draft, self.user, reason="Nope.")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        draft.refresh_from_db()
        self.assertEqual(draft.status, Requisition.Status.DRAFT)

    def test_a_returned_requisition_cannot_be_returned_again(self):
        requisition = self.submit()
        self.return_for_revision(requisition, self.head, reason="First.")
        response = self.return_for_revision(requisition, self.user, reason="Second.")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_returned_requisition_cannot_be_approved(self):
        requisition = self.submit()
        self.return_for_revision(
            requisition, self.head, reason="Correct the quantities."
        )
        self.client.force_authenticate(self.user)
        response = self.client.post(
            f"{BASE}{requisition.pk}/approve/", format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    # ------------------------------------------------------- notifications
    def test_return_notifies_the_requester_with_the_reason(self):
        requisition = self.submit()
        self.return_for_revision(
            requisition, self.head, reason="Correct the quantities."
        )
        notification = Notification.objects.filter(
            recipient=self.user, title="Requisition returned for revision"
        ).latest("created_at")
        self.assertIn("Correct the quantities.", notification.message)

    # -------------------------------------------------------------- audit
    def test_return_is_audited_with_the_reason_and_the_status_change(self):
        requisition = self.submit()
        self.return_for_revision(
            requisition, self.head, reason="Correct the quantities."
        )
        audit = AuditLog.objects.filter(
            module="requisitions",
            object_id=str(requisition.pk),
            action=AuditLog.Action.RETURN,
        ).latest("created_at")

        self.assertEqual(audit.actor, self.head)
        self.assertIsNotNone(audit.created_at)
        self.assertIn("Correct the quantities.", audit.details)
        self.assertEqual(
            audit.changes["status"]["from"], Requisition.Status.SUBMITTED
        )
        self.assertEqual(
            audit.changes["status"]["to"], Requisition.Status.RETURNED_FOR_REVISION
        )
        self.assertEqual(
            audit.changes["return_reason"]["to"], "Correct the quantities."
        )

    # ------------------------------------------------------ the new round
    def test_returned_requisition_leaves_the_approval_pool(self):
        requisition = self.submit()
        self.return_for_revision(
            requisition, self.head, reason="Correct the quantities."
        )

        self.client.force_authenticate(self.other_user)
        listing = self.client.get(BASE)
        self.assertEqual(listing.status_code, status.HTTP_200_OK)
        self.assertEqual(listing.data["count"], 0)

    def test_other_users_cannot_edit_a_returned_requisition(self):
        requisition = self.submit()
        self.return_for_revision(
            requisition, self.head, reason="Correct the quantities."
        )

        self.client.force_authenticate(self.other_user)
        patch = self.client.patch(
            f"{BASE}{requisition.pk}/", {"title": "Hijacked"}, format="json"
        )
        self.assertEqual(patch.status_code, status.HTTP_404_NOT_FOUND)

    def test_returned_requisition_can_be_edited_by_the_requester(self):
        requisition = self.submit()
        self.return_for_revision(
            requisition, self.head, reason="Correct the quantities."
        )

        self.client.force_authenticate(self.user)
        patch = self.client.patch(
            f"{BASE}{requisition.pk}/",
            {
                "items": [
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 9,
                        "estimated_unit_cost": "10.00",
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(patch.status_code, status.HTTP_200_OK, patch.data)

        requisition.refresh_from_db()
        item = RequisitionItem.objects.filter(requisition=requisition).get()
        self.assertEqual(item.quantity, 9)

    def test_returned_requisition_can_be_resubmitted(self):
        requisition = self.submit()
        self.return_for_revision(
            requisition, self.head, reason="Correct the quantities."
        )

        self.client.force_authenticate(self.user)
        resubmit = self.client.post(
            f"{BASE}{requisition.pk}/submit/", format="json"
        )
        self.assertEqual(resubmit.status_code, status.HTTP_200_OK, resubmit.data)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.return_reason, "")
        self.assertIsNone(requisition.returned_at)

    def test_resubmitted_requisition_reaches_the_approver_again(self):
        requisition = self.submit()
        self.return_for_revision(
            requisition, self.head, reason="Correct the quantities."
        )

        self.client.force_authenticate(self.user)
        self.client.post(f"{BASE}{requisition.pk}/submit/", format="json")

        self.assertTrue(
            Notification.objects.filter(
                recipient=self.head, event=NotificationEvent.APPROVAL_REQUEST
            ).exists()
        )


class SpecificationDelegationTests(RequisitionTestBase):
    """Technical specification delegation (REQ-06)."""

    def delegate(self, requisition, delegate, note=""):
        self.client.force_authenticate(self.user)
        return self.client.post(
            f"{BASE}{requisition.pk}/delegate/",
            {"delegated_to": delegate.id, "note": note},
            format="json",
        )

    def submit_specifications(self, requisition, user, text):
        self.client.force_authenticate(user)
        return self.client.post(
            f"{BASE}{requisition.pk}/specifications/",
            {"technical_specifications": text},
            format="json",
        )

    def test_requester_delegates_and_delegate_is_notified(self):
        requisition = self.make_requisition()
        response = self.delegate(
            requisition, self.other_user, note="Please fill in the specs."
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], "PENDING")
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.other_user,
                event=NotificationEvent.SPECIFICATION_ASSIGNED,
            ).exists()
        )

    def test_cannot_delegate_to_self(self):
        requisition = self.make_requisition()
        response = self.delegate(requisition, self.user)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cannot_delegate_a_non_draft(self):
        requisition = self.make_requisition()
        requisition.status = Requisition.Status.SUBMITTED
        requisition.save(update_fields=["status"])
        response = self.delegate(requisition, self.other_user)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_only_one_pending_delegation(self):
        requisition = self.make_requisition()
        first = self.delegate(requisition, self.other_user)
        self.assertEqual(first.status_code, 201, first.data)
        second = self.delegate(requisition, self.head)
        self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)

    def test_submit_is_blocked_while_a_delegation_is_pending(self):
        requisition = self.make_requisition()
        self.delegate(requisition, self.other_user)

        self.client.force_authenticate(self.user)
        response = self.client.post(f"{BASE}{requisition.pk}/submit/", format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("pending", response.data["detail"].lower())

    def test_delegate_saves_specifications_and_returns_request(self):
        requisition = self.make_requisition()
        self.delegate(requisition, self.other_user)

        response = self.submit_specifications(
            requisition, self.other_user, "Must be ergonomic and adjustable."
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        requisition.refresh_from_db()
        self.assertEqual(
            requisition.technical_specifications, "Must be ergonomic and adjustable."
        )
        delegation = requisition.specification_delegations.first()
        self.assertEqual(delegation.status, "RETURNED")
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.user,
                event=NotificationEvent.SPECIFICATION_RETURNED,
            ).exists()
        )

        # The requester can now submit.
        self.client.force_authenticate(self.user)
        submit = self.client.post(f"{BASE}{requisition.pk}/submit/", format="json")
        self.assertEqual(submit.status_code, status.HTTP_200_OK, submit.data)

    def test_only_the_assigned_delegate_can_save_specifications(self):
        requisition = self.make_requisition()
        self.delegate(requisition, self.other_user)

        response = self.submit_specifications(requisition, self.head, "Not mine.")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_blank_specifications_are_rejected(self):
        requisition = self.make_requisition()
        self.delegate(requisition, self.other_user)

        response = self.submit_specifications(requisition, self.other_user, "   ")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_delegate_lists_their_delegations(self):
        requisition = self.make_requisition()
        self.delegate(requisition, self.other_user)

        self.client.force_authenticate(self.other_user)
        response = self.client.get(f"{BASE}specification-delegations/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["requisition"], requisition.pk)


class StatusTrackingTests(RequisitionTestBase):
    """REQ-07: track the status and read review comments."""

    def setUp(self):
        super().setUp()
        ApprovalLevel.objects.all().delete()
        self.level_one = ApprovalLevel.objects.create(
            name="Department Head", order=1, role="Reviewer"
        )
        self.level_two = ApprovalLevel.objects.create(
            name="Finance", order=2, role="Finance"
        )

    def submit(self, requisition=None):
        requisition = requisition or self.make_requisition()
        self.client.force_authenticate(self.user)
        response = self.client.post(f"{BASE}{requisition.pk}/submit/", format="json")
        self.assertEqual(response.status_code, 200, response.data)
        return requisition

    def track(self, requisition, as_user=None):
        self.client.force_authenticate(as_user or self.user)
        return self.client.get(f"{BASE}{requisition.pk}/tracking/")

    def reject(self, requisition, reason="Quotes missing."):
        self.client.force_authenticate(self.head)
        return self.client.post(
            f"{BASE}{requisition.pk}/reject/", {"reason": reason}, format="json"
        )

    def test_tracking_shows_current_status_and_level(self):
        requisition = self.submit()
        response = self.track(requisition)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "SUBMITTED")
        self.assertEqual(response.data["current_level_name"], "Department Head")
        self.assertFalse(response.data["needs_changes"])
        self.assertEqual(response.data["reviews"], [])
        self.assertEqual(
            [(stage["name"], stage["state"]) for stage in response.data["approval_stages"]],
            [("Department Head", "current"), ("Finance", "upcoming")],
        )

    def test_rejection_comment_is_visible_to_the_requester(self):
        requisition = self.submit()
        self.assertEqual(self.reject(requisition).status_code, 200)

        response = self.track(requisition)
        self.assertEqual(response.data["status"], "REJECTED")
        self.assertFalse(response.data["needs_changes"])
        latest = response.data["latest_review"]
        self.assertEqual(latest["decision"], "rejected")
        self.assertEqual(latest["comment"], "Quotes missing.")
        self.assertEqual(latest["level_name"], "Department Head")
        self.assertEqual(latest["reviewer"], self.head.id)

    def test_a_rejected_request_keeps_its_review_history(self):
        requisition = self.submit()
        self.reject(requisition)

        self.client.force_authenticate(self.user)
        resubmit = self.client.post(
            f"{BASE}{requisition.pk}/submit/", format="json"
        )
        self.assertEqual(resubmit.status_code, 400)

        response = self.track(requisition)
        self.assertEqual(response.data["status"], "REJECTED")
        self.assertEqual(len(response.data["reviews"]), 1)

    def test_approval_appears_in_the_timeline(self):
        requisition = self.submit()
        self.client.force_authenticate(self.head)
        self.client.post(f"{BASE}{requisition.pk}/approve/", format="json")

        response = self.track(requisition)
        self.assertEqual(response.data["reviews"][0]["decision"], "approved")
        self.assertEqual(response.data["reviews"][0]["level_name"], "Department Head")
        self.assertEqual(response.data["current_level_name"], "Finance")
        self.assertEqual(
            [stage["state"] for stage in response.data["approval_stages"]],
            ["completed", "current"],
        )

    def test_rejection_is_stored_as_a_review(self):
        requisition = self.submit()
        self.reject(requisition, reason="No funding code.")
        review = RequisitionReview.objects.get(requisition=requisition)
        self.assertEqual(review.comment, "No funding code.")
        self.assertEqual(review.decision, RequisitionReview.Decision.REJECTED)

    def test_drafts_cannot_be_tracked_by_other_users(self):
        draft = self.make_requisition()
        response = self.track(draft, as_user=self.other_user)
        self.assertEqual(response.status_code, 404)


# --------------------------------------------------------------------------
# Request review (DH-004): a Department Head reviews their department's requests
# --------------------------------------------------------------------------
class RequestReviewTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        ApprovalLevel.objects.all().delete()
        self.admin = make_user("admin")
        self.admin.is_staff = True
        self.admin.save()

        self.other_head = make_user("otherhead")
        self.other_department = Department.objects.create(
            name="Mathematics", code="MAT", head=self.other_head
        )

    def submitted(self, user=None, **overrides):
        requisition = self.make_requisition(user=user)
        requisition.status = Requisition.Status.SUBMITTED
        requisition.submitted_at = timezone.now()
        for field, value in overrides.items():
            setattr(requisition, field, value)
        requisition.save()
        return requisition

    def as_head(self):
        self.client.force_authenticate(self.head)

    # ---------------------------------------------------------------- list
    def test_head_sees_submitted_requests_of_their_department(self):
        mine = self.submitted()
        self.as_head()
        response = self.client.get(REVIEW_BASE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["id"] for r in response.data["results"]], [mine.id])

    def test_department_head_with_budget_holder_role_still_sees_department_requests(self):
        from django.contrib.auth.models import Group
        self.head.groups.add(Group.objects.get_or_create(name='Budget Holder')[0])
        mine = self.submitted()
        self.submitted(department=self.other_department)
        self.as_head()
        from unittest.mock import patch
        with patch('configuration.services.activate_due_configurations'):
            response = self.client.get(REVIEW_BASE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r['id'] for r in response.data['results']], [mine.pk])

    def test_drafts_are_not_listed_for_review(self):
        self.make_requisition()
        self.as_head()
        response = self.client.get(REVIEW_BASE)
        self.assertEqual(response.data["count"], 0)

    def test_returned_requests_are_not_listed_for_review(self):
        self.submitted(status=Requisition.Status.RETURNED_FOR_REVISION)
        self.as_head()
        response = self.client.get(REVIEW_BASE)
        self.assertEqual(response.data["count"], 0)

    def test_rejected_requests_are_not_listed_for_review(self):
        self.submitted(status=Requisition.Status.REJECTED)
        self.as_head()
        response = self.client.get(REVIEW_BASE)
        self.assertEqual(response.data["count"], 0)

    def test_requests_of_other_departments_are_not_listed(self):
        self.submitted(department=self.other_department)
        self.as_head()
        response = self.client.get(REVIEW_BASE)
        self.assertEqual(response.data["count"], 0)

    def test_heads_own_requests_are_not_listed_for_review(self):
        self.submitted(user=self.head)
        self.as_head()
        response = self.client.get(REVIEW_BASE)
        self.assertEqual(response.data["count"], 0)

    def test_a_user_who_is_not_a_head_sees_an_empty_list(self):
        self.submitted()
        self.client.force_authenticate(self.other_user)
        response = self.client.get(REVIEW_BASE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)

    def test_list_searches_by_title(self):
        chairs = self.submitted(title="Office chairs")
        self.submitted(title="Cleaning contract")
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}?search=chair")
        self.assertEqual([r["id"] for r in response.data["results"]], [chairs.id])

    def test_list_is_paginated(self):
        for _ in range(3):
            self.submitted()
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}?page_size=2")
        self.assertEqual(response.data["count"], 3)
        self.assertEqual(len(response.data["results"]), 2)
        self.assertIsNotNone(response.data["next"])

    def test_admin_sees_every_submitted_request(self):
        first = self.submitted()
        second = self.submitted(department=self.other_department)
        self.client.force_authenticate(self.admin)
        response = self.client.get(REVIEW_BASE)
        self.assertEqual(
            {r["id"] for r in response.data["results"]}, {first.id, second.id}
        )

    # -------------------------------------------------------------- detail
    def test_detail_shows_information_costs_and_status(self):
        requisition = self.submitted()
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["title"], "Test request")
        self.assertEqual(response.data["status"], "SUBMITTED")
        self.assertEqual(response.data["department_name"], "Science")

        item = response.data["items"][0]
        self.assertEqual(item["catalogue_item_name"], "Office chair")
        self.assertEqual(item["quantity"], 2)
        self.assertEqual(Decimal(str(item["estimated_unit_cost"])), Decimal("10.00"))
        self.assertEqual(Decimal(str(item["line_total"])), Decimal("20.00"))
        self.assertEqual(
            Decimal(str(response.data["estimated_total"])), Decimal("20.00")
        )

    def test_detail_total_adds_up_every_item(self):
        requisition = self.submitted()
        RequisitionItem.objects.create(
            requisition=requisition,
            catalogue_item=self.goods_item,
            quantity=3,
            estimated_unit_cost=Decimal("5.50"),
        )
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(
            Decimal(str(response.data["estimated_total"])), Decimal("36.50")
        )

    def test_detail_without_items_has_no_total(self):
        requisition = self.submitted()
        requisition.items.all().delete()
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["estimated_total"])
        self.assertEqual(response.data["items"], [])

    def test_detail_shows_the_attachments(self):
        requisition = self.submitted()
        RequisitionAttachment.objects.create(
            requisition=requisition,
            file=pdf("quotation.pdf"),
            original_name="quotation.pdf",
            uploaded_by=self.user,
        )
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(len(response.data["attachments"]), 1)
        attachment = response.data["attachments"][0]
        self.assertEqual(attachment["original_name"], "quotation.pdf")
        self.assertEqual(attachment["uploaded_by"], self.user.id)
        self.assertTrue(attachment["file"])

    def test_detail_without_attachments_returns_an_empty_list(self):
        requisition = self.submitted()
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(response.data["attachments"], [])

    def test_detail_tells_the_head_they_can_approve(self):
        level = ApprovalLevel.objects.create(name="Department Head", order=1, role="Reviewer")
        requisition = self.submitted(current_level=level)
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertTrue(response.data["can_approve"])

    def test_detail_says_no_when_the_request_is_not_at_my_level(self):
        requisition = self.submitted()
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertFalse(response.data["can_approve"])

    def test_detail_says_no_when_the_request_is_not_submitted(self):
        level = ApprovalLevel.objects.create(name="Department Head", order=1, role="Reviewer")
        requisition = self.submitted(current_level=level, status=Requisition.Status.APPROVED)
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertFalse(response.data["can_approve"])

    def test_detail_shows_when_approval_completes_the_workflow(self):
        level = ApprovalLevel.objects.create(name="Department Head", order=1, role="Reviewer")
        requisition = self.submitted(current_level=level)
        self.as_head()

        without_rule = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertFalse(without_rule.data["approval_completes_workflow"])

        ApprovalRule.objects.create(
            name="Head band", level=level, min_amount=0, max_amount=Decimal("100.00")
        )
        with_rule = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertFalse(with_rule.data["approval_completes_workflow"])

        ApprovalRule.objects.all().update(max_amount=Decimal("5.00"))
        over = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertFalse(over.data["approval_completes_workflow"])

    def test_admin_can_open_the_review(self):
        requisition = self.submitted()
        self.client.force_authenticate(self.admin)
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(response.status_code, 200)

    def test_non_head_cannot_open_the_review(self):
        requisition = self.submitted()
        self.client.force_authenticate(self.other_user)
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(response.status_code, 403)

    def test_head_of_another_department_cannot_open_the_review(self):
        requisition = self.submitted()
        self.client.force_authenticate(self.other_head)
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(response.status_code, 403)

    def test_head_cannot_review_their_own_request(self):
        requisition = self.submitted(user=self.head)
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(response.status_code, 403)

    def test_draft_without_a_department_is_refused_not_an_error(self):
        draft = self.make_requisition()
        draft.department = None
        draft.save()
        response = self.client.get(f"{REVIEW_BASE}{draft.id}/")
        self.assertEqual(response.status_code, 403)

    def test_unknown_request_is_not_found(self):
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}999999/")
        self.assertEqual(response.status_code, 404)

    def test_someone_elses_draft_is_not_found(self):
        draft = self.make_requisition(user=self.other_user)
        self.as_head()
        response = self.client.get(f"{REVIEW_BASE}{draft.id}/")
        self.assertEqual(response.status_code, 404)

    def test_review_records_access_without_changing_the_request(self):
        requisition = self.submitted()
        self.as_head()
        self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertFalse(Notification.objects.exists())
        audit = AuditLog.objects.get(action=AuditLog.Action.VIEW)
        self.assertEqual(audit.actor_id, self.head.pk)
        self.assertEqual(audit.object_id, str(requisition.pk))


# --------------------------------------------------------------------------
# My requisitions (DH-002 / DH-003): a Department Head's own requests
# --------------------------------------------------------------------------
class MyRequisitionTestBase(TemporaryMediaMixin, APITestCase):
    def setUp(self):
        self.user = make_user("depthead")
        self.other_user = make_user("someone")
        self.client.force_authenticate(self.user)

        self.department = Department.objects.create(
            name="Science", code="SCI", head=self.user
        )
        self.goods_item = CatalogueItem.objects.create(
            name="Office chair", type=CatalogueItem.ItemType.GOODS
        )
        self.services_item = CatalogueItem.objects.create(
            name="Cleaning", type=CatalogueItem.ItemType.SERVICES
        )
        self.inactive_item = CatalogueItem.objects.create(
            name="Old desk", type=CatalogueItem.ItemType.GOODS, is_active=False
        )

    def payload(self, **overrides):
        data = {
            "title": "Office chairs",
            "department": self.department.id,
            "request_type": "goods",
            "items": [
                {
                    "catalogue_item": self.goods_item.id,
                    "quantity": 5,
                    "estimated_unit_cost": "10.00",
                }
            ],
        }
        data.update(overrides)
        return data

    def partial_payload(self, **overrides):
        data = {"title": "Half finished request", "department": self.department.id}
        data.update(overrides)
        return data

    def make_request(
        self,
        user=None,
        request_status=Requisition.Status.DRAFT,
        with_items=True,
        with_cost=True,
        **overrides,
    ):
        fields = dict(
            requester=user or self.user,
            department=self.department,
            title="Test request",
            request_type=Requisition.RequestType.GOODS,
            status=request_status,
        )
        fields.update(overrides)
        my_request = Requisition.objects.create(**fields)
        if with_items:
            RequisitionItem.objects.create(
                requisition=my_request,
                catalogue_item=self.goods_item,
                quantity=2,
                estimated_unit_cost=Decimal("10.00") if with_cost else None,
            )
        return my_request


class MySaveDraftTests(MyRequisitionTestBase):
    def test_save_draft_creates_a_draft(self):
        response = self.client.post(MY_BASE, self.payload(), format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "DRAFT")
        self.assertEqual(response.data["requester"], self.user.id)
        self.assertEqual(len(response.data["items"]), 1)

    def test_save_draft_allows_partial_data(self):
        response = self.client.post(MY_BASE, self.partial_payload(), format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "DRAFT")
        self.assertEqual(response.data["request_type"], "")
        self.assertEqual(response.data["items"], [])

    def test_save_draft_keeps_the_estimated_cost(self):
        response = self.client.post(MY_BASE, self.payload(), format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            Decimal(str(response.data["items"][0]["estimated_unit_cost"])),
            Decimal("10.00"),
        )

    def test_partial_draft_can_be_completed_later(self):
        created = self.client.post(MY_BASE, self.partial_payload(), format="json")
        response = self.client.patch(
            f"{MY_BASE}{created.data['id']}/",
            {
                "request_type": "goods",
                "items": [
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 3,
                        "estimated_unit_cost": "10.00",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["request_type"], "goods")
        self.assertEqual(len(response.data["items"]), 1)

    def test_requires_title(self):
        data = self.partial_payload()
        del data["title"]
        response = self.client.post(MY_BASE, data, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("title", response.data)

    def test_rejects_blank_title(self):
        response = self.client.post(
            MY_BASE, self.partial_payload(title="   "), format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("title", response.data)

    def test_department_is_optional_for_a_draft(self):
        data = self.partial_payload()
        del data["department"]
        response = self.client.post(MY_BASE, data, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertIsNone(response.data["department"])
        self.assertIsNone(response.data["department_name"])

    def test_rejects_invalid_request_type(self):
        response = self.client.post(
            MY_BASE, self.payload(request_type="furniture"), format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_rejects_inactive_item(self):
        data = self.payload(
            items=[{"catalogue_item": self.inactive_item.id, "quantity": 1}]
        )
        response = self.client.post(MY_BASE, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_rejects_zero_quantity(self):
        data = self.payload(
            items=[{"catalogue_item": self.goods_item.id, "quantity": 0}]
        )
        response = self.client.post(MY_BASE, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_rejects_a_zero_estimated_cost(self):
        data = self.payload(
            items=[
                {
                    "catalogue_item": self.goods_item.id,
                    "quantity": 1,
                    "estimated_unit_cost": "0",
                }
            ]
        )
        response = self.client.post(MY_BASE, data, format="json")
        self.assertEqual(response.status_code, 400)

    def test_rejects_item_of_the_wrong_type(self):
        data = self.payload(
            items=[{"catalogue_item": self.services_item.id, "quantity": 1}]
        )
        response = self.client.post(MY_BASE, data, format="json")
        self.assertEqual(response.status_code, 400)

    @requires_auth
    def test_requires_login(self):
        self.client.force_authenticate(None)
        response = self.client.post(MY_BASE, self.payload(), format="json")
        self.assertIn(response.status_code, (401, 403))


class MyListAndDetailTests(MyRequisitionTestBase):
    def test_list_returns_only_my_requests(self):
        mine_draft = self.make_request()
        mine_submitted = self.make_request(
            request_status=Requisition.Status.SUBMITTED
        )
        self.make_request(user=self.other_user)
        self.make_request(
            user=self.other_user, request_status=Requisition.Status.SUBMITTED
        )
        response = self.client.get(MY_BASE)
        self.assertEqual(response.status_code, 200)
        results = response.data["results"]
        self.assertEqual(
            [r["id"] for r in results], [mine_submitted.id, mine_draft.id]
        )

    def test_list_filters_by_status(self):
        mine_draft = self.make_request()
        mine_submitted = self.make_request(
            request_status=Requisition.Status.SUBMITTED
        )

        response = self.client.get(f"{MY_BASE}?status=draft")
        self.assertEqual([r["id"] for r in response.data["results"]], [mine_draft.id])

        response = self.client.get(f"{MY_BASE}?status=SUBMITTED")
        self.assertEqual(
            [r["id"] for r in response.data["results"]], [mine_submitted.id]
        )

    def test_list_searches_by_title(self):
        chairs = self.make_request(title="Office chairs")
        self.make_request(title="Cleaning contract")
        response = self.client.get(f"{MY_BASE}?search=chair")
        self.assertEqual([r["id"] for r in response.data["results"]], [chairs.id])

    def test_list_is_paginated(self):
        for _ in range(3):
            self.make_request()
        response = self.client.get(f"{MY_BASE}?page_size=2")
        self.assertEqual(response.data["count"], 3)
        self.assertEqual(len(response.data["results"]), 2)
        self.assertIsNotNone(response.data["next"])

    def test_submitted_requests_show_their_status(self):
        mine = self.make_request(
            request_status=Requisition.Status.SUBMITTED,
            submitted_at=timezone.now(),
        )
        response = self.client.get(MY_BASE)
        result = response.data["results"][0]
        self.assertEqual(result["id"], mine.id)
        self.assertEqual(result["status"], "SUBMITTED")
        self.assertEqual(result["status_display"], "Submitted")
        self.assertIsNotNone(result["submitted_at"])

    def test_get_my_request(self):
        mine = self.make_request()
        response = self.client.get(f"{MY_BASE}{mine.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["title"], "Test request")

    def test_cannot_see_someone_elses_request(self):
        theirs = self.make_request(user=self.other_user)
        response = self.client.get(f"{MY_BASE}{theirs.id}/")
        self.assertEqual(response.status_code, 404)


class MyUpdateDraftTests(MyRequisitionTestBase):
    def test_patch_title_on_draft(self):
        mine = self.make_request()
        response = self.client.patch(
            f"{MY_BASE}{mine.id}/", {"title": "New title"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        mine.refresh_from_db()
        self.assertEqual(mine.title, "New title")

    def test_patch_replaces_items(self):
        mine = self.make_request()
        response = self.client.patch(
            f"{MY_BASE}{mine.id}/",
            {
                "items": [
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 9,
                        "estimated_unit_cost": "10.00",
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mine.items.count(), 1)
        self.assertEqual(mine.items.first().quantity, 9)

    def test_patch_updates_the_estimated_cost(self):
        mine = self.make_request(with_cost=False)
        response = self.client.patch(
            f"{MY_BASE}{mine.id}/",
            {
                "items": [
                    {
                        "catalogue_item": self.goods_item.id,
                        "quantity": 2,
                        "estimated_unit_cost": "15.75",
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(mine.items.first().estimated_unit_cost, Decimal("15.75"))

    def test_patch_keeps_items_when_omitted(self):
        mine = self.make_request()
        response = self.client.patch(
            f"{MY_BASE}{mine.id}/", {"title": "Renamed"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mine.items.count(), 1)

    def test_request_type_can_be_changed_while_draft(self):
        mine = self.make_request(with_items=False)
        response = self.client.patch(
            f"{MY_BASE}{mine.id}/", {"request_type": "services"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        mine.refresh_from_db()
        self.assertEqual(mine.request_type, "services")

    def test_emergency_flag_requires_justification(self):
        mine = self.make_request()
        response = self.client.patch(
            f"{MY_BASE}{mine.id}/", {"is_emergency": True}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("emergency_justification", response.data)

    def test_cannot_patch_after_submit(self):
        mine = self.make_request(request_status=Requisition.Status.SUBMITTED)
        response = self.client.patch(
            f"{MY_BASE}{mine.id}/", {"title": "Late edit"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("detail", response.data)

    def test_cannot_patch_someone_elses_request(self):
        theirs = self.make_request(user=self.other_user)
        response = self.client.patch(
            f"{MY_BASE}{theirs.id}/", {"title": "Their title"}, format="json"
        )
        self.assertEqual(response.status_code, 404)


class MySubmitDraftTests(MyRequisitionTestBase):
    def setUp(self):
        super().setUp()
        # Remove any seeded levels so the level below is the only one.
        ApprovalLevel.objects.all().delete()
        self.level_one = ApprovalLevel.objects.create(
            name="Budget Holder", order=1, role="Budget Holder"
        )

    def test_submit_moves_draft_to_submitted(self):
        mine = self.make_request()
        response = self.client.post(f"{MY_BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "SUBMITTED")
        self.assertEqual(response.data["current_level"], self.level_one.id)
        mine.refresh_from_db()
        self.assertIsNotNone(mine.submitted_at)

    def test_submit_a_partial_draft_is_rejected(self):
        created = self.client.post(MY_BASE, self.partial_payload(), format="json")
        response = self.client.post(f"{MY_BASE}{created.data['id']}/submit/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("request_type", response.data)
        self.assertIn("items", response.data)

    def test_cannot_submit_without_items(self):
        mine = self.make_request(with_items=False)
        response = self.client.post(f"{MY_BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("items", response.data)

    def test_can_submit_without_an_estimated_cost(self):
        mine = self.make_request(with_cost=False)
        response = self.client.post(f"{MY_BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 200, response.data)
        mine.refresh_from_db()
        self.assertEqual(mine.status, Requisition.Status.SUBMITTED)

    def test_cannot_submit_without_a_department(self):
        mine = self.make_request(department=None)
        response = self.client.post(f"{MY_BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("department", response.data)

    def test_cannot_submit_twice(self):
        mine = self.make_request()
        self.client.post(f"{MY_BASE}{mine.id}/submit/")
        response = self.client.post(f"{MY_BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("detail", response.data)

    def test_cannot_submit_someone_elses_request(self):
        theirs = self.make_request(user=self.other_user)
        response = self.client.post(f"{MY_BASE}{theirs.id}/submit/")
        self.assertEqual(response.status_code, 404)

    def test_emergency_submit_requires_justification(self):
        mine = self.make_request(is_emergency=True)
        response = self.client.post(f"{MY_BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("emergency_justification", response.data)

    def test_submit_blocked_by_pending_specification_delegation(self):
        mine = self.make_request()
        SpecificationDelegation.objects.create(
            requisition=mine,
            delegated_by=self.user,
            delegated_to=self.other_user,
        )
        response = self.client.post(f"{MY_BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("detail", response.data)

    def test_mismatched_items_are_caught_at_submit(self):
        # A goods item cannot ride along on a services request.
        mine = self.make_request(request_type=Requisition.RequestType.SERVICES)
        response = self.client.post(f"{MY_BASE}{mine.id}/submit/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("items", response.data)


# --------------------------------------------------------------------------
# Supporting documents (DH-002)
# --------------------------------------------------------------------------
class MyAttachmentTests(MyRequisitionTestBase):
    def url(self, requisition):
        return f"{MY_BASE}{requisition.id}/attachments/"

    def attach(self, requisition, name="quotation.pdf"):
        return RequisitionAttachment.objects.create(
            requisition=requisition,
            file=pdf(name),
            original_name=name,
            uploaded_by=self.user,
        )

    def test_upload_attaches_a_document(self):
        mine = self.make_request()
        response = self.client.post(
            self.url(mine), {"file": pdf("quotation.pdf")}, format="multipart"
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["original_name"], "quotation.pdf")
        self.assertEqual(response.data["uploaded_by"], self.user.id)
        self.assertEqual(mine.attachments.count(), 1)

    def test_upload_is_audited(self):
        mine = self.make_request()
        self.client.post(
            self.url(mine), {"file": pdf("quotation.pdf")}, format="multipart"
        )
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                action=AuditLog.Action.CREATE,
                details__icontains="quotation.pdf",
            ).exists()
        )

    def test_upload_requires_a_file(self):
        mine = self.make_request()
        response = self.client.post(self.url(mine), {}, format="multipart")
        self.assertEqual(response.status_code, 400)
        self.assertIn("file", response.data)

    def test_rejects_a_disallowed_file_type(self):
        mine = self.make_request()
        response = self.client.post(
            self.url(mine),
            {"file": SimpleUploadedFile("virus.exe", b"MZ")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("file", response.data)
        self.assertEqual(mine.attachments.count(), 0)

    def test_rejects_an_oversized_file(self):
        mine = self.make_request()
        big = SimpleUploadedFile("big.pdf", b"x" * (5 * 1024 * 1024 + 1))
        response = self.client.post(
            self.url(mine), {"file": big}, format="multipart"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("file", response.data)
        self.assertEqual(mine.attachments.count(), 0)

    def test_cannot_upload_after_submit(self):
        mine = self.make_request(request_status=Requisition.Status.SUBMITTED)
        response = self.client.post(
            self.url(mine), {"file": pdf()}, format="multipart"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(mine.attachments.count(), 0)

    def test_returned_requisition_accepts_uploads(self):
        mine = self.make_request(
            request_status=Requisition.Status.RETURNED_FOR_REVISION
        )
        response = self.client.post(
            self.url(mine), {"file": pdf()}, format="multipart"
        )
        self.assertEqual(response.status_code, 201, response.data)

    def test_cannot_upload_to_someone_elses_request(self):
        theirs = self.make_request(user=self.other_user)
        response = self.client.post(
            self.url(theirs), {"file": pdf()}, format="multipart"
        )
        self.assertEqual(response.status_code, 404)

    def test_list_returns_the_attachments(self):
        mine = self.make_request()
        self.attach(mine, "first.pdf")
        self.attach(mine, "second.pdf")
        response = self.client.get(self.url(mine))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [a["original_name"] for a in response.data],
            ["first.pdf", "second.pdf"],
        )

    def test_cannot_list_someone_elses_attachments(self):
        theirs = self.make_request(user=self.other_user)
        self.attach(theirs)
        response = self.client.get(self.url(theirs))
        self.assertEqual(response.status_code, 404)

    def test_delete_removes_a_document(self):
        mine = self.make_request()
        attachment = self.attach(mine)
        response = self.client.delete(f"{self.url(mine)}{attachment.id}/")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(mine.attachments.count(), 0)

    def test_cannot_delete_after_submit(self):
        mine = self.make_request()
        attachment = self.attach(mine)
        mine.status = Requisition.Status.SUBMITTED
        mine.save()
        response = self.client.delete(f"{self.url(mine)}{attachment.id}/")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(mine.attachments.count(), 1)

    def test_cannot_delete_a_document_of_another_request(self):
        mine = self.make_request()
        other_mine = self.make_request()
        attachment = self.attach(other_mine)
        response = self.client.delete(f"{self.url(mine)}{attachment.id}/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(other_mine.attachments.count(), 1)

    def test_attachments_are_deleted_with_the_draft(self):
        mine = self.make_request()
        self.attach(mine)
        response = self.client.delete(f"{BASE}{mine.id}/")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(RequisitionAttachment.objects.count(), 0)


@override_settings(MEDIA_ROOT=ATTACHMENT_FILE_MEDIA_TMP)
class RequisitionAttachmentFileTests(MyRequisitionTestBase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(ATTACHMENT_FILE_MEDIA_TMP, ignore_errors=True)

    def file_url(self, requisition, attachment):
        return reverse(
            "requisition-attachment-file",
            kwargs={"pk": requisition.pk, "attachment_id": attachment.pk},
        )

    def attach(self, requisition, name, content):
        return RequisitionAttachment.objects.create(
            requisition=requisition,
            file=SimpleUploadedFile(name, content),
            original_name=name,
            uploaded_by=self.user,
        )

    def test_requester_can_open_a_draft_pdf_inline(self):
        requisition = self.make_request()
        content = b"%PDF-1.4 private attachment"
        attachment = self.attach(requisition, "quote.pdf", content)

        response = self.client.get(self.file_url(requisition, attachment))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), content)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response["Content-Disposition"].startswith("inline;"))
        self.assertEqual(response["Content-Length"], str(len(content)))
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Content-Security-Policy"], "sandbox")

    def test_department_head_can_open_submitted_request_image(self):
        requisition = self.make_request(request_status=Requisition.Status.SUBMITTED)
        approver = make_user("attachment-reviewer")
        self.department.head = approver
        self.department.save(update_fields=["head"])
        content = b"\x89PNG\r\nprivate image"
        attachment = self.attach(requisition, "receipt.png", content)
        self.client.force_authenticate(approver)

        response = self.client.get(self.file_url(requisition, attachment))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), content)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertTrue(response["Content-Disposition"].startswith("inline;"))

    def test_word_document_is_sent_as_an_attachment(self):
        requisition = self.make_request()
        attachment = self.attach(requisition, "quote.docx", b"word document")

        response = self.client.get(self.file_url(requisition, attachment))
        self.addCleanup(response.close)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Disposition"].startswith("attachment;"))
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    def test_another_user_cannot_open_a_draft_or_returned_request(self):
        for request_status in (
            Requisition.Status.DRAFT,
            Requisition.Status.RETURNED_FOR_REVISION,
        ):
            with self.subTest(status=request_status):
                requisition = self.make_request(
                    user=self.other_user, request_status=request_status
                )
                attachment = self.attach(requisition, "private.pdf", b"private")
                response = self.client.get(self.file_url(requisition, attachment))
                self.assertEqual(response.status_code, 404)

    def test_store_manager_is_forbidden(self):
        requisition = self.make_request()
        attachment = self.attach(requisition, "quote.pdf", b"private")
        manager = make_user("attachment-store-manager")
        manager.groups.add(Group.objects.get_or_create(name="Store Manager")[0])
        self.client.force_authenticate(manager)

        response = self.client.get(self.file_url(requisition, attachment))

        # P3: Store Managers may open only their own requests; another user's is not found.
        self.assertEqual(response.status_code, 404)

    def test_anonymous_user_is_rejected(self):
        requisition = self.make_request()
        attachment = self.attach(requisition, "quote.pdf", b"private")
        self.client.force_authenticate(None)

        response = self.client.get(self.file_url(requisition, attachment))

        self.assertIn(response.status_code, (401, 403))

    def test_attachment_from_another_requisition_is_not_exposed(self):
        requisition = self.make_request()
        other_requisition = self.make_request()
        attachment = self.attach(other_requisition, "other.pdf", b"private")

        response = self.client.get(self.file_url(requisition, attachment))

        self.assertEqual(response.status_code, 404)

    def test_missing_stored_file_returns_404(self):
        requisition = self.make_request()
        attachment = self.attach(requisition, "missing.pdf", b"private")
        attachment.file.storage.delete(attachment.file.name)

        response = self.client.get(self.file_url(requisition, attachment))

        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.data["detail"], "The stored document could not be found."
        )

    def test_serializer_returns_file_endpoint_urls_with_or_without_request(self):
        requisition = self.make_request()
        attachment = self.attach(requisition, "quote.pdf", b"private")
        path = self.file_url(requisition, attachment)

        serializer_without_request = RequisitionAttachmentSerializer(attachment)
        self.assertEqual(serializer_without_request.data["download_url"], path)
        self.assertEqual(serializer_without_request.data["file"], path)

        request = APIRequestFactory().get("/")
        serializer_with_request = RequisitionAttachmentSerializer(
            attachment, context={"request": request}
        )
        self.assertEqual(serializer_with_request.data["download_url"], path)
        self.assertEqual(
            serializer_with_request.data["file"],
            request.build_absolute_uri(path),
        )


class MyAdminOverrideTests(MyRequisitionTestBase):
    def setUp(self):
        super().setUp()
        self.admin = make_user("admin")
        self.admin.is_staff = True
        self.admin.save()

    def test_admin_sees_everyones_requests(self):
        mine = self.make_request()
        theirs = self.make_request(user=self.other_user)
        self.client.force_authenticate(self.admin)
        response = self.client.get(MY_BASE)
        self.assertEqual(
            {r["id"] for r in response.data["results"]}, {mine.id, theirs.id}
        )


class MyAuditTests(MyRequisitionTestBase):
    def my_audits(self):
        return AuditLog.objects.filter(module="requisitions")

    def test_save_draft_is_audited(self):
        response = self.client.post(MY_BASE, self.payload(), format="json")
        audit = self.my_audits().get()
        self.assertEqual(audit.action, AuditLog.Action.CREATE)
        self.assertEqual(audit.object_id, str(response.data["id"]))

    def test_update_is_audited_with_changes(self):
        mine = self.make_request()
        self.client.patch(f"{MY_BASE}{mine.id}/", {"title": "Changed"}, format="json")
        audit = self.my_audits().get()
        self.assertEqual(audit.action, AuditLog.Action.UPDATE)
        self.assertEqual(
            audit.changes["title"], {"from": "Test request", "to": "Changed"}
        )

    def test_submit_is_audited(self):
        mine = self.make_request()
        self.client.post(f"{MY_BASE}{mine.id}/submit/")
        audit = self.my_audits().get()
        self.assertEqual(audit.action, AuditLog.Action.OTHER)
        self.assertEqual(
            audit.changes["status"]["to"], Requisition.Status.SUBMITTED
        )

    def test_failed_submit_is_not_audited(self):
        mine = self.make_request(with_items=False)
        self.client.post(f"{MY_BASE}{mine.id}/submit/")
        self.assertFalse(self.my_audits().exists())


class MyNotificationTests(MyRequisitionTestBase):
    def requester_notifications(self):
        return Notification.objects.filter(recipient=self.user)

    def test_save_draft_notifies_requester(self):
        response = self.client.post(MY_BASE, self.payload(), format="json")
        notification = self.requester_notifications().get()
        self.assertEqual(notification.title, "Draft saved")
        self.assertEqual(notification.related_type, "requisitions.Requisition")
        self.assertEqual(notification.related_id, str(response.data["id"]))

    def test_update_notifies_requester(self):
        mine = self.make_request()
        self.client.patch(f"{MY_BASE}{mine.id}/", {"title": "Changed"}, format="json")
        self.assertEqual(
            self.requester_notifications()
            .filter(title="Draft updated")
            .count(),
            1,
        )

    def test_list_and_detail_send_no_notification(self):
        self.make_request()
        self.client.get(MY_BASE)
        self.assertFalse(Notification.objects.exists())

    def test_submit_notifies_requester(self):
        mine = self.make_request()
        self.client.post(f"{MY_BASE}{mine.id}/submit/")
        notification = self.requester_notifications().get()
        self.assertEqual(notification.title, "Requisition submitted")
        self.assertEqual(notification.related_id, str(mine.id))

    def test_failed_submit_sends_no_notification(self):
        mine = self.make_request(with_items=False)
        self.client.post(f"{MY_BASE}{mine.id}/submit/")
        self.assertFalse(Notification.objects.exists())


class MyUrlTests(MyRequisitionTestBase):
    def test_urls_reverse(self):
        mine = self.make_request()
        self.assertEqual(reverse("my-requisition-list"), MY_BASE)
        self.assertEqual(
            reverse("my-requisition-detail", args=[mine.id]), f"{MY_BASE}{mine.id}/"
        )
        self.assertEqual(
            reverse("my-requisition-submit", args=[mine.id]),
            f"{MY_BASE}{mine.id}/submit/",
        )
        self.assertEqual(
            reverse("my-requisition-attachments", args=[mine.id]),
            f"{MY_BASE}{mine.id}/attachments/",
        )
        self.assertEqual(
            reverse("my-requisition-attachment-detail", args=[mine.id, 7]),
            f"{MY_BASE}{mine.id}/attachments/7/",
        )

    def test_review_urls_reverse(self):
        mine = self.make_request()
        self.assertEqual(reverse("requisition-review-list"), REVIEW_BASE)
        self.assertEqual(
            reverse("requisition-review-detail", args=[mine.id]),
            f"{REVIEW_BASE}{mine.id}/",
        )
@override_settings(PMS_OPEN_ACCESS=True)
class PurchaseRequestPermissionTests(MyRequisitionTestBase):
    """Financial controls must apply even during open-access integration."""

    def test_anonymous_cannot_create_on_either_endpoint(self):
        self.client.force_authenticate(None)
        for url in (BASE, MY_BASE):
            with self.subTest(url=url):
                response = self.client.post(url, self.payload(), format="json")
                self.assertEqual(response.status_code, 403)
        self.assertFalse(Requisition.objects.exists())

    def test_non_head_cannot_create_on_either_endpoint(self):
        self.client.force_authenticate(self.other_user)
        for url in (BASE, MY_BASE):
            with self.subTest(url=url):
                response = self.client.post(url, self.payload(), format="json")
                self.assertEqual(response.status_code, 403)
        self.assertFalse(Requisition.objects.exists())
        self.assertFalse(AuditLog.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_assigned_member_can_save_update_and_submit_on_both_endpoints(self):
        from departments.models import DepartmentMembership
        DepartmentMembership.objects.create(user=self.other_user, department=self.department)
        self.client.force_authenticate(self.other_user)
        ApprovalLevel.objects.create(name="Department review", order=1, role="Department Head")
        for prefix in (BASE, MY_BASE):
            with self.subTest(prefix=prefix):
                response = self.client.post(prefix, self.payload(), format="json")
                self.assertEqual(response.status_code, 201, response.data)
                request_id = response.data["id"]
                self.assertEqual(response.data["status"], Requisition.Status.DRAFT)
                self.assertEqual(response.data["requester"], self.other_user.pk)
                response = self.client.patch(
                    f"{prefix}{request_id}/", self.payload(title="Updated request"), format="json",
                )
                self.assertEqual(response.status_code, 200, response.data)
                response = self.client.post(f"{prefix}{request_id}/submit/", format="json")
                self.assertEqual(response.status_code, 200, response.data)
                saved = Requisition.objects.get(pk=request_id)
                self.assertNotEqual(saved.status, Requisition.Status.DRAFT)
                self.assertEqual(saved.department_id, self.department.pk)

    def test_member_cannot_create_for_another_department_or_inactive_membership(self):
        from departments.models import DepartmentMembership
        membership = DepartmentMembership.objects.create(user=self.other_user, department=self.department)
        self.client.force_authenticate(self.other_user)
        other_department = Department.objects.create(name="Other", code="OTHER")
        response = self.client.post(MY_BASE, self.payload(department=other_department.pk), format="json")
        self.assertEqual(response.status_code, 403)
        membership.is_active = False
        membership.save(update_fields=["is_active"])
        response = self.client.post(MY_BASE, self.payload(), format="json")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Requisition.objects.exists())

    def test_head_cannot_create_for_another_department(self):
        other_department = Department.objects.create(name="Finance", code="FIN")
        for url in (BASE, MY_BASE):
            with self.subTest(url=url):
                response = self.client.post(
                    url, self.payload(department=other_department.pk), format="json",
                )
                self.assertEqual(response.status_code, 403)
        self.assertFalse(Requisition.objects.exists())

    def test_inactive_department_cannot_create(self):
        self.department.is_active = False
        self.department.save(update_fields=["is_active"])
        response = self.client.post(MY_BASE, self.payload(), format="json")
        self.assertEqual(response.status_code, 403)

    def test_admin_without_head_assignment_cannot_create(self):
        self.other_user.is_staff = True
        self.other_user.save(update_fields=["is_staff"])
        self.client.force_authenticate(self.other_user)
        response = self.client.post(MY_BASE, self.payload(), format="json")
        self.assertEqual(response.status_code, 403)

    def test_cannot_move_draft_to_another_department(self):
        mine = self.make_request()
        other_department = Department.objects.create(name="Finance", code="FIN")
        for prefix in (BASE, MY_BASE):
            with self.subTest(prefix=prefix):
                response = self.client.patch(
                    f"{prefix}{mine.pk}/", {"department": other_department.pk}, format="json",
                )
                self.assertEqual(response.status_code, 403)
        mine.refresh_from_db()
        self.assertEqual(mine.department_id, self.department.pk)

    def test_head_can_create_using_session_with_global_auth_disabled(self):
        self.client.force_authenticate(None)
        self.client.force_login(self.user)
        response = self.client.post(MY_BASE, self.payload(), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["requester"], self.user.pk)

    def test_head_and_admin_cannot_approve_their_own_request(self):
        level = ApprovalLevel.objects.create(name="Head", order=1, role="Approver")
        mine = self.make_request(request_status=Requisition.Status.SUBMITTED, current_level=level)
        for admin in (False, True):
            with self.subTest(admin=admin):
                self.user.is_staff = admin
                self.user.is_superuser = admin
                self.user.save(update_fields=["is_staff", "is_superuser"])
                response = self.client.post(f"{BASE}{mine.pk}/approve/", format="json")
                self.assertEqual(response.status_code, 403)
        mine.refresh_from_db()
        self.assertEqual(mine.status, Requisition.Status.SUBMITTED)
        self.assertEqual(mine.current_level_id, level.pk)
        self.assertFalse(RequisitionReview.objects.exists())
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.APPROVE).exists())

    def test_admin_requester_is_not_notified_or_listed_as_own_approver(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.other_user.is_superuser = True
        self.other_user.save(update_fields=["is_superuser"])
        ApprovalLevel.objects.create(name="Head", order=1, role="Approver")
        mine = self.make_request()
        response = self.client.post(f"{MY_BASE}{mine.pk}/submit/", format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            [person["id"] for person in response.data["pending_approvers"]],
            [self.other_user.pk],
        )
        approvals = Notification.objects.filter(event=NotificationEvent.APPROVAL_REQUEST)
        self.assertFalse(approvals.filter(recipient=self.user).exists())
        self.assertTrue(approvals.filter(recipient=self.other_user).exists())

class ConfiguredApprovalTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        # Global order deliberately differs from the configured route order.
        self.unrelated = ApprovalLevel.objects.create(name="Unrelated", order=1, role="Other")
        self.head_level = ApprovalLevel.objects.create(
            name="Head", order=10, role="Department Head", approval_limit="20.00",
        )
        self.finance_level = ApprovalLevel.objects.create(name="Finance", order=5, role="Finance")
        self.finance = make_user("finance")
        self.finance.groups.add(Group.objects.create(name="Finance"))
        today = organisation_today()
        year = FinancialYear.objects.create(
            name="Configured approval year",
            start_date=today.replace(month=1, day=1),
            end_date=today.replace(month=12, day=31),
        )
        center = CostCenter.objects.create(
            name="Configured approval allocation", code="CONFIG-APPROVAL",
            department=self.department, owner=self.head,
        )
        BudgetAllocation.objects.create(
            cost_center=center, financial_year=year, amount="1000.00"
        )
        self.route = WorkflowRoute.objects.create(name="Goods", code="GOODS", requisition_type="goods")
        WorkflowRouteStage.objects.create(route=self.route, name="Head review", order=1, approval_level=self.head_level)
        WorkflowRouteStage.objects.create(route=self.route, name="Finance review", order=2, approval_level=self.finance_level)

    def pending(self, **kwargs):
        requisition = self.make_requisition(**kwargs)
        response = self.client.post(f"{BASE}{requisition.pk}/submit/", format="json")
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        return requisition

    def approve_as(self, requisition, user=None):
        actor = user or self.head
        self.client.force_authenticate(actor)
        validation = self.validate_budget_if_finance(requisition, actor)
        if validation is not None:
            return validation
        return self.client.post(f"{BASE}{requisition.pk}/approve/", format="json")

    def test_submission_and_approval_follow_route_order_and_notify_next_approver(self):
        requisition = self.pending()
        self.assertEqual(requisition.current_level_id, self.head_level.pk)
        response = self.approve_as(requisition)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "SUBMITTED")
        self.assertEqual(response.data["current_level"], self.finance_level.pk)
        self.assertEqual(response.data["pending_approvers"][0]["id"], self.finance.pk)
        self.assertTrue(Notification.objects.filter(recipient=self.finance, event=NotificationEvent.APPROVAL_REQUEST).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.user, title="Approval stage updated").exists())
        review = RequisitionReview.objects.get(requisition=requisition)
        self.assertEqual(review.decision, RequisitionReview.Decision.APPROVED)
        self.assertEqual(review.reviewer_id, self.head.pk)
        audit = AuditLog.objects.get(action=AuditLog.Action.APPROVE, object_id=str(requisition.pk))
        self.assertEqual(audit.actor_id, self.head.pk)
        self.assertIsNotNone(audit.created_at)
        self.assertEqual(audit.changes["current_level"], {"from": self.head_level.pk, "to": self.finance_level.pk})
        self.assertEqual(audit.changes["status"], {"from": "SUBMITTED", "to": "SUBMITTED"})

    def test_final_stage_marks_approved_and_audits_status(self):
        requisition = self.pending()
        self.assertEqual(self.approve_as(requisition).status_code, 200)
        response = self.approve_as(requisition, self.finance)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "APPROVED")
        self.assertIsNone(response.data["current_level"])
        audit = AuditLog.objects.get(action=AuditLog.Action.APPROVE, actor=self.finance)
        self.assertEqual(audit.changes["status"], {"from": "SUBMITTED", "to": "APPROVED"})
        self.assertTrue(Notification.objects.filter(recipient=self.user, title="Requisition approved").exists())
        self.assertEqual(self.approve_as(requisition, self.finance).status_code, 400)
        self.assertEqual(RequisitionReview.objects.filter(requisition=requisition).count(), 2)

    def test_total_at_limit_is_allowed_but_one_cent_over_is_denied(self):
        for limit, expected in (("20.00", 200), ("19.99", 403)):
            with self.subTest(limit=limit):
                self.client.force_authenticate(self.user)
                requisition = self.pending()
                self.head_level.approval_limit = Decimal(limit)
                self.head_level.save(update_fields=["approval_limit"])
                response = self.approve_as(requisition)
                self.assertEqual(response.status_code, expected, response.data)
                if expected == 403:
                    requisition.refresh_from_db()
                    self.assertEqual(requisition.current_level_id, self.head_level.pk)
                    self.assertFalse(RequisitionReview.objects.filter(requisition=requisition).exists())
                    self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.APPROVE, object_id=str(requisition.pk)).exists())

    def test_authority_covers_the_sum_of_all_items(self):
        requisition = self.pending()
        RequisitionItem.objects.create(requisition=requisition, catalogue_item=self.goods_item, quantity=1, estimated_unit_cost="0.01")
        self.assertEqual(self.approve_as(requisition).status_code, 403)

    def test_admin_cannot_bypass_limit_when_they_are_the_department_head(self):
        self.head.is_staff = True
        self.head.save(update_fields=["is_staff"])
        self.head_level.approval_limit = Decimal("19.99")
        self.head_level.save(update_fields=["approval_limit"])
        self.assertEqual(self.approve_as(self.pending()).status_code, 403)

    def test_other_head_and_role_member_cannot_approve_department_stage(self):
        Department.objects.create(name="Other", code="OTHER", head=self.other_user)
        self.other_user.groups.add(Group.objects.create(name="Department Head"))
        self.assertEqual(self.approve_as(self.pending(), self.other_user).status_code, 403)

    def test_inactive_level_or_missing_cost_cannot_be_approved(self):
        requisition = self.pending()
        requisition.items.update(estimated_unit_cost=None)
        self.assertEqual(self.approve_as(requisition).status_code, 400)
        requisition.items.update(estimated_unit_cost="10.00")
        self.head_level.is_active = False
        self.head_level.save(update_fields=["is_active"])
        self.assertEqual(self.approve_as(requisition).status_code, 400)
        self.assertFalse(RequisitionReview.objects.exists())

    def test_invalid_future_stage_cannot_silently_finish_workflow(self):
        requisition = self.pending()
        self.finance_level.is_active = False
        self.finance_level.save(update_fields=["is_active"])
        self.assertEqual(self.approve_as(requisition).status_code, 400)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, "SUBMITTED")
        self.assertFalse(RequisitionReview.objects.exists())

    def test_limit_does_not_skip_later_required_stages(self):
        ApprovalRule.objects.create(
            name="Head authority", level=self.head_level, max_amount=Decimal("1000000.00"),
        )
        self.head_level.approval_limit = Decimal("1000000.00")
        self.head_level.save(update_fields=["approval_limit"])
        response = self.approve_as(self.pending())
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "SUBMITTED")
        self.assertEqual(response.data["current_level"], self.finance_level.pk)

    def test_head_dashboard_tracks_the_configured_department_stage(self):
        requisition = self.pending()
        self.client.force_authenticate(self.head)
        response = self.client.get("/api/department/dashboard/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["pending_approvals_count"], 1)
        self.assertEqual(response.data["pending_approvals"][0]["id"], requisition.pk)
        self.assertEqual(self.approve_as(requisition).status_code, 200)
        self.assertEqual(self.client.get("/api/department/dashboard/").data["pending_approvals_count"], 0)

    def test_audit_failure_rolls_back_decision_status_and_notifications(self):
        requisition = self.pending()
        notification_count = Notification.objects.count()
        self.client.force_authenticate(self.head)
        with patch("requisitions.views.record_audit", side_effect=RuntimeError("Audit unavailable")):
            with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                self.client.post(f"{BASE}{requisition.pk}/approve/", format="json")
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, "SUBMITTED")
        self.assertEqual(requisition.current_level_id, self.head_level.pk)
        self.assertFalse(RequisitionReview.objects.exists())
        self.assertEqual(Notification.objects.count(), notification_count)


@unittest.skipUnless(connection.vendor == "postgresql", "Verifies PostgreSQL row locking.")
class ConcurrentApprovalTests(APITransactionTestCase):
    def test_simultaneous_head_confirmations_record_only_one_decision(self):
        requester = make_user("concurrent-requester")
        head = make_user("concurrent-head")
        department = Department.objects.create(name="Science", code="SCI", head=head)
        level = ApprovalLevel.objects.create(name="Head", order=1, role="Head", approval_limit="100.00")
        finance = ApprovalLevel.objects.create(name="Finance", order=2, role="Finance")
        item = CatalogueItem.objects.create(name="Chair", type="goods")
        requisition = Requisition.objects.create(
            requester=requester, department=department, title="Chairs", request_type="goods",
            status="SUBMITTED", current_level=level,
        )
        RequisitionItem.objects.create(requisition=requisition, catalogue_item=item, quantity=1, estimated_unit_cost="10.00")
        barrier = Barrier(2)

        def confirm():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=head.pk))
                barrier.wait(timeout=30)
                response = client.post(f"{BASE}{requisition.pk}/approve/", format="json")
                return response.status_code, response.data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [executor.submit(confirm) for _ in range(2)]
            responses = [attempt.result(timeout=60) for attempt in attempts]
        self.assertEqual(sorted(code for code, _ in responses), [200, 403], responses)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, "SUBMITTED")
        self.assertEqual(requisition.current_level_id, finance.pk)
        self.assertEqual(RequisitionReview.objects.filter(requisition=requisition).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.APPROVE, object_id=str(requisition.pk)).count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=requester, title="Approval stage updated").count(), 1)


# --------------------------------------------------------------------------
# Department budget (DH-008): a Department Head views their department's budget
# --------------------------------------------------------------------------
def money(value):
    return Decimal(str(value))


class DepartmentBudgetTests(RequisitionTestBase):
    """The budgets are configured by an administrator as budget allocations;
    the Department Head sees them with what their requests have used."""

    def setUp(self):
        super().setUp()
        today = organisation_today()
        self.year = FinancialYear.objects.create(
            name="FY current",
            start_date=today - timedelta(days=100),
            end_date=today + timedelta(days=200),
        )
        self.past_year = FinancialYear.objects.create(
            name="FY past",
            start_date=today - timedelta(days=465),
            end_date=today - timedelta(days=101),
        )
        self.labs = CostCenter.objects.create(
            name="Labs", code="CC-LAB", department=self.department
        )
        self.library = CostCenter.objects.create(
            name="Library", code="CC-LIB", department=self.department
        )
        self.labs_allocation = BudgetAllocation.objects.create(
            cost_center=self.labs, financial_year=self.year, amount=Decimal("1000.00")
        )
        self.library_allocation = BudgetAllocation.objects.create(
            cost_center=self.library,
            financial_year=self.year,
            amount=Decimal("500.00"),
        )
        BudgetLine.objects.create(
            allocation=self.labs_allocation,
            name="Equipment",
            code="EQ",
            gl_code="5100",
            amount=Decimal("600.00"),
        )
        BudgetLine.objects.create(
            allocation=self.labs_allocation,
            name="Supplies",
            code="SUP",
            gl_code="5200",
            amount=Decimal("400.00"),
        )

        self.admin = make_user("admin")
        self.admin.is_staff = True
        self.admin.save()
        self.other_head = make_user("otherhead")
        self.other_department = Department.objects.create(
            name="Mathematics", code="MAT", head=self.other_head
        )
        self.client.force_authenticate(self.head)

    def budget(self, **params):
        return self.client.get(BUDGET_BASE, params)

    def request_in(
        self,
        request_status,
        quantity=1,
        cost="100.00",
        submitted_at=None,
        department=None,
    ):
        requisition = Requisition.objects.create(
            requester=self.user,
            department=department or self.department,
            title="Budget test",
            request_type=Requisition.RequestType.GOODS,
            status=request_status,
            submitted_at=submitted_at or timezone.now(),
        )
        RequisitionItem.objects.create(
            requisition=requisition,
            catalogue_item=self.goods_item,
            quantity=quantity,
            estimated_unit_cost=None if cost is None else Decimal(cost),
        )
        return requisition

    # ---------------------------------------------------------------- AC 1
    def test_head_sees_the_allocated_budget_of_their_department(self):
        response = self.budget()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["department"]["name"], "Science")
        self.assertEqual(response.data["financial_year"]["name"], "FY current")
        self.assertTrue(response.data["has_budget"])
        self.assertEqual(money(response.data["allocated"]), Decimal("1500.00"))
        self.assertEqual(money(response.data["committed"]), Decimal("0"))
        self.assertEqual(money(response.data["spent"]), Decimal("0"))
        self.assertEqual(money(response.data["available"]), Decimal("1500.00"))
        self.assertEqual(money(response.data["utilization_percent"]), Decimal("0"))

    def test_cost_centres_and_budget_lines_are_listed(self):
        response = self.budget()
        centers = {c["code"]: c for c in response.data["cost_centers"]}
        self.assertEqual(set(centers), {"CC-LAB", "CC-LIB"})
        self.assertEqual(money(centers["CC-LAB"]["allocated"]), Decimal("1000.00"))
        lines = {line["code"]: line for line in centers["CC-LAB"]["lines"]}
        self.assertEqual(set(lines), {"EQ", "SUP"})
        self.assertEqual(lines["EQ"]["gl_code"], "5100")
        self.assertEqual(money(lines["EQ"]["amount"]), Decimal("600.00"))
        self.assertEqual(centers["CC-LIB"]["lines"], [])

    def test_figures_follow_the_status_of_the_requests(self):
        self.request_in(Requisition.Status.SUBMITTED, cost="100.00")
        self.request_in(Requisition.Status.APPROVED, cost="200.00")
        self.request_in(Requisition.Status.RECEIVED, cost="50.00")
        self.request_in(Requisition.Status.DELIVERED, cost="50.00")
        self.request_in(Requisition.Status.DISPUTED, cost="25.00")
        self.request_in(Requisition.Status.VERIFIED, cost="400.00")

        response = self.budget()
        self.assertEqual(money(response.data["pending"]), Decimal("100.00"))
        self.assertEqual(money(response.data["committed"]), Decimal("725.00"))
        self.assertEqual(money(response.data["spent"]), Decimal("0.00"))
        self.assertEqual(money(response.data["available"]), Decimal("775.00"))
        self.assertEqual(
            money(response.data["utilization_percent"]), Decimal("48.33")
        )

    def test_quantity_is_part_of_the_amount(self):
        self.request_in(Requisition.Status.APPROVED, quantity=5, cost="10.00")
        response = self.budget()
        self.assertEqual(money(response.data["committed"]), Decimal("50.00"))

    def test_requests_not_in_the_workflow_are_not_counted(self):
        self.request_in(Requisition.Status.DRAFT)
        self.request_in(Requisition.Status.RETURNED_FOR_REVISION)
        self.request_in(Requisition.Status.REJECTED)
        response = self.budget()
        self.assertEqual(money(response.data["pending"]), Decimal("0"))
        self.assertEqual(money(response.data["committed"]), Decimal("0"))
        self.assertEqual(money(response.data["available"]), Decimal("1500.00"))

    def test_items_without_a_cost_count_as_zero(self):
        self.request_in(Requisition.Status.APPROVED, cost=None)
        response = self.budget()
        self.assertEqual(money(response.data["committed"]), Decimal("0"))

    def test_other_departments_requests_are_not_counted(self):
        self.request_in(
            Requisition.Status.APPROVED, department=self.other_department
        )
        response = self.budget()
        self.assertEqual(money(response.data["committed"]), Decimal("0"))

    def test_other_departments_allocations_are_not_counted(self):
        center = CostCenter.objects.create(
            name="Maths lab", code="CC-MAT", department=self.other_department
        )
        BudgetAllocation.objects.create(
            cost_center=center, financial_year=self.year, amount=Decimal("9999.00")
        )
        response = self.budget()
        self.assertEqual(money(response.data["allocated"]), Decimal("1500.00"))

    def test_requests_are_placed_in_the_year_they_were_submitted(self):
        long_ago = timezone.now() - timedelta(days=400)
        self.request_in(
            Requisition.Status.APPROVED, cost="100.00", submitted_at=long_ago
        )

        current = self.budget()
        self.assertEqual(money(current.data["committed"]), Decimal("0"))

        past = self.budget(financial_year=self.past_year.pk)
        self.assertEqual(money(past.data["committed"]), Decimal("100.00"))

    # ------------------------------------------------- admin configured
    def test_a_changed_allocation_changes_the_figures(self):
        self.request_in(Requisition.Status.APPROVED, cost="100.00")
        self.labs_allocation.amount = Decimal("2000.00")
        self.labs_allocation.save()

        response = self.budget()
        self.assertEqual(money(response.data["allocated"]), Decimal("2500.00"))
        self.assertEqual(money(response.data["available"]), Decimal("2400.00"))

    def test_a_department_without_a_budget_reports_it(self):
        self.client.force_authenticate(self.other_head)
        response = self.budget()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["has_budget"])
        self.assertEqual(money(response.data["allocated"]), Decimal("0"))
        self.assertEqual(money(response.data["available"]), Decimal("0"))
        self.assertIsNone(response.data["utilization_percent"])
        self.assertEqual(response.data["cost_centers"], [])

    def test_the_current_year_is_used_by_default(self):
        response = self.budget()
        self.assertEqual(response.data["financial_year"]["id"], self.year.pk)

    def test_the_most_recent_year_is_used_when_none_is_current(self):
        today = organisation_today()
        FinancialYear.objects.all().update(
            end_date=today - timedelta(days=10), start_date=today - timedelta(days=300)
        )
        FinancialYear.objects.filter(pk=self.past_year.pk).update(
            start_date=today - timedelta(days=700),
            end_date=today - timedelta(days=301),
        )
        response = self.budget()
        self.assertEqual(response.data["financial_year"]["id"], self.year.pk)

    def test_no_financial_year_gives_an_empty_budget(self):
        BudgetLine.objects.all().delete()
        BudgetAllocation.objects.all().delete()
        FinancialYear.objects.all().delete()
        response = self.budget()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["financial_year"])
        self.assertFalse(response.data["has_budget"])
        self.assertEqual(response.data["available_years"], [])

    def test_another_financial_year_can_be_selected(self):
        BudgetAllocation.objects.create(
            cost_center=self.labs,
            financial_year=self.past_year,
            amount=Decimal("300.00"),
        )
        response = self.budget(financial_year=self.past_year.pk)
        self.assertEqual(response.data["financial_year"]["name"], "FY past")
        self.assertEqual(money(response.data["allocated"]), Decimal("300.00"))

    def test_the_available_years_are_listed(self):
        response = self.budget()
        self.assertEqual(
            [y["id"] for y in response.data["available_years"]],
            [self.year.pk, self.past_year.pk],
        )

    def test_unknown_financial_year_is_not_found(self):
        response = self.budget(financial_year=99999)
        self.assertEqual(response.status_code, 404)

    def test_invalid_financial_year_is_rejected(self):
        response = self.budget(financial_year="abc")
        self.assertEqual(response.status_code, 400)

    # -------------------------------------------------------- permissions
    def test_a_user_who_is_not_a_head_cannot_view_a_budget(self):
        self.client.force_authenticate(self.user)
        response = self.budget()
        self.assertEqual(response.status_code, 403)

    def test_a_head_cannot_view_another_departments_budget(self):
        response = self.budget(department=self.other_department.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["department"]["name"], "Science")

    def test_an_administrator_must_name_the_department(self):
        self.client.force_authenticate(self.admin)
        response = self.budget()
        self.assertEqual(response.status_code, 400)

    def test_an_administrator_can_view_any_department(self):
        self.client.force_authenticate(self.admin)
        response = self.budget(department=self.department.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(money(response.data["allocated"]), Decimal("1500.00"))

    def test_an_administrator_gets_not_found_for_an_unknown_department(self):
        self.client.force_authenticate(self.admin)
        response = self.budget(department=99999)
        self.assertEqual(response.status_code, 404)

    def test_an_administrator_cannot_use_an_invalid_department(self):
        self.client.force_authenticate(self.admin)
        response = self.budget(department="abc")
        self.assertEqual(response.status_code, 400)

    def test_viewing_a_budget_changes_nothing(self):
        self.request_in(Requisition.Status.APPROVED)
        self.budget()
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(AuditLog.objects.exists())

    # ---------------------------------------------------------------- AC 2
    def submitted_request(self, request_status=Requisition.Status.SUBMITTED):
        requisition = self.make_requisition()  # 2 x 10.00 = 20.00
        requisition.status = request_status
        requisition.submitted_at = timezone.now()
        requisition.save()
        return requisition

    def review(self, requisition):
        return self.client.get(f"{REVIEW_BASE}{requisition.id}/")

    def test_review_shows_the_budget_and_the_effect_of_the_request(self):
        requisition = self.submitted_request()
        response = self.review(requisition)
        self.assertEqual(response.status_code, 200, response.data)

        budget = response.data["department_budget"]
        self.assertTrue(budget["has_budget"])
        self.assertEqual(money(budget["allocated"]), Decimal("1500.00"))
        self.assertEqual(money(budget["available"]), Decimal("1500.00"))
        self.assertEqual(money(budget["pending"]), Decimal("20.00"))
        self.assertEqual(money(budget["request_total"]), Decimal("20.00"))
        self.assertEqual(
            money(budget["available_after_request"]), Decimal("1480.00")
        )
        self.assertFalse(budget["exceeds_available"])
        self.assertEqual(budget["financial_year"]["name"], "FY current")

    def test_review_flags_a_request_that_exceeds_the_available_budget(self):
        BudgetAllocation.objects.filter(pk=self.labs_allocation.pk).update(
            amount=Decimal("5.00")
        )
        BudgetAllocation.objects.filter(pk=self.library_allocation.pk).update(
            amount=Decimal("5.00")
        )
        BudgetLine.objects.all().delete()
        requisition = self.submitted_request()

        budget = self.review(requisition).data["department_budget"]
        self.assertEqual(money(budget["available"]), Decimal("10.00"))
        self.assertEqual(
            money(budget["available_after_request"]), Decimal("-10.00")
        )
        self.assertTrue(budget["exceeds_available"])

    def test_review_does_not_count_an_approved_request_twice(self):
        requisition = self.submitted_request(Requisition.Status.APPROVED)
        budget = self.review(requisition).data["department_budget"]
        self.assertEqual(money(budget["committed"]), Decimal("20.00"))
        self.assertEqual(money(budget["available"]), Decimal("1480.00"))
        self.assertEqual(
            money(budget["available_after_request"]), Decimal("1480.00")
        )

    def test_review_without_a_budget_requires_exception_review(self):
        BudgetLine.objects.all().delete()
        BudgetAllocation.objects.all().delete()
        requisition = self.submitted_request()
        budget = self.review(requisition).data["department_budget"]
        self.assertFalse(budget["has_budget"])
        self.assertTrue(budget["exceeds_available"])
        self.assertTrue(budget["requires_exception"])

    def test_review_uses_the_year_the_request_was_submitted_in(self):
        requisition = self.submitted_request()
        requisition.submitted_at = timezone.now() - timedelta(days=400)
        requisition.save()
        BudgetAllocation.objects.create(
            cost_center=self.labs,
            financial_year=self.past_year,
            amount=Decimal("300.00"),
        )
        budget = self.review(requisition).data["department_budget"]
        self.assertEqual(budget["financial_year"]["name"], "FY past")
        self.assertEqual(money(budget["allocated"]), Decimal("300.00"))


# --------------------------------------------------------------------------
# Non-catalogue items: a line that has no catalogue entry
# --------------------------------------------------------------------------
class NonCatalogueItemTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        self.department.head = self.user
        self.department.save(update_fields=["head"])

    def custom_item(self, **overrides):
        item = {
            "custom_name": "Whiteboard markers",
            "custom_details": "Assorted colours, chisel tip",
            "unit": "box",
            "quantity": 4,
            "estimated_unit_cost": "12.50",
        }
        item.update(overrides)
        return item

    def catalogue_line(self, **overrides):
        item = {
            "catalogue_item": self.goods_item.id,
            "quantity": 2,
            "estimated_unit_cost": "10.00",
        }
        item.update(overrides)
        return item

    def create(self, items, **overrides):
        return self.client.post(BASE, self.payload(items=items, **overrides), format="json")

    def test_a_draft_can_hold_a_non_catalogue_item(self):
        response = self.create([self.custom_item()])
        self.assertEqual(response.status_code, 201, response.data)
        item = response.data["items"][0]
        self.assertIsNone(item["catalogue_item"])
        self.assertIsNone(item["catalogue_item_name"])
        self.assertEqual(item["item_name"], "Whiteboard markers")
        self.assertEqual(item["custom_name"], "Whiteboard markers")
        self.assertEqual(item["custom_details"], "Assorted colours, chisel tip")
        self.assertEqual(item["unit"], "box")
        self.assertEqual(item["quantity"], 4)
        self.assertEqual(Decimal(str(item["estimated_unit_cost"])), Decimal("12.50"))

    def test_a_catalogue_item_reports_its_name_as_the_item_name(self):
        response = self.create([self.catalogue_line()])
        item = response.data["items"][0]
        self.assertEqual(item["item_name"], "Office chair")
        self.assertEqual(item["catalogue_item_name"], "Office chair")

    def test_the_unit_can_be_set_on_a_catalogue_item_too(self):
        response = self.create([self.catalogue_line(unit="piece")])
        self.assertEqual(response.data["items"][0]["unit"], "piece")

    def test_a_line_needs_a_catalogue_item_or_a_name(self):
        response = self.create([{"quantity": 1}])
        self.assertEqual(response.status_code, 400)
        self.assertIn("items", response.data)
        self.assertFalse(Requisition.objects.exists())

    def test_a_blank_name_is_not_a_name(self):
        response = self.create([self.custom_item(custom_name="   ")])
        self.assertEqual(response.status_code, 400)
        self.assertIn("items", response.data)

    def test_optional_text_fields_can_be_null(self):
        response = self.create(
            [self.custom_item(custom_details=None, unit=None, notes=None)]
        )
        self.assertEqual(response.status_code, 201, response.data)
        stored = RequisitionItem.objects.get(requisition_id=response.data["id"])
        self.assertEqual(stored.custom_details, "")
        self.assertEqual(stored.unit, "")
        self.assertEqual(stored.notes, "")

    def test_a_catalogue_line_may_send_empty_custom_fields(self):
        response = self.create(
            [self.catalogue_line(custom_name="", custom_details=None, unit=None)]
        )
        self.assertEqual(response.status_code, 201, response.data)

    def test_a_catalogue_and_a_non_catalogue_item_can_share_a_request(self):
        response = self.create([self.catalogue_line(), self.custom_item()])
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(len(response.data["items"]), 2)

    def test_the_type_check_only_applies_to_catalogue_items(self):
        wrong = self.create(
            [{"catalogue_item": self.services_item.id, "quantity": 1}]
        )
        self.assertEqual(wrong.status_code, 400)
        # A non-catalogue item takes the type of the request it is in.
        goods = self.create([self.custom_item()])
        self.assertEqual(goods.status_code, 201, goods.data)
        services = self.create([self.custom_item()], request_type="services")
        self.assertEqual(services.status_code, 201, services.data)

    def test_the_request_type_can_change_with_only_non_catalogue_items(self):
        created = self.create([self.custom_item()])
        response = self.client.patch(
            f"{BASE}{created.data['id']}/", {"request_type": "services"}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["items"][0]["item_type"], "services")

    def test_changing_the_type_still_checks_the_catalogue_items(self):
        created = self.create([self.catalogue_line(), self.custom_item()])
        response = self.client.patch(
            f"{BASE}{created.data['id']}/", {"request_type": "services"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("items", response.data)

    def test_the_items_can_be_replaced_with_a_non_catalogue_item(self):
        mine = self.make_requisition()
        response = self.client.patch(
            f"{BASE}{mine.id}/", {"items": [self.custom_item()]}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        item = mine.items.get()
        self.assertIsNone(item.catalogue_item)
        self.assertEqual(item.custom_name, "Whiteboard markers")

    def test_a_request_of_non_catalogue_items_can_be_submitted(self):
        created = self.create([self.custom_item()])
        response = self.client.post(f"{BASE}{created.data['id']}/submit/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "SUBMITTED")

    def test_submit_accepts_a_non_catalogue_item_without_a_cost(self):
        created = self.create([self.custom_item(estimated_unit_cost=None)])
        response = self.client.post(f"{BASE}{created.data['id']}/submit/")
        self.assertEqual(response.status_code, 200, response.data)

    def test_submit_with_a_mix_of_items_checks_only_the_catalogue_ones(self):
        created = self.create([self.catalogue_line(), self.custom_item()])
        response = self.client.post(f"{BASE}{created.data['id']}/submit/")
        self.assertEqual(response.status_code, 200, response.data)

    def test_a_non_catalogue_item_is_part_of_the_estimated_total(self):
        from .services import requisition_total

        created = self.create([self.catalogue_line(), self.custom_item()])
        requisition = Requisition.objects.get(pk=created.data["id"])
        # 2 x 10.00 + 4 x 12.50
        self.assertEqual(requisition_total(requisition), Decimal("70.00"))

    def test_the_review_shows_a_non_catalogue_item(self):
        self.department.head = self.head
        self.department.save(update_fields=["head"])
        requisition = self.make_requisition(with_items=False)
        RequisitionItem.objects.create(
            requisition=requisition,
            custom_name="Whiteboard markers",
            custom_details="Assorted colours",
            unit="box",
            quantity=4,
            estimated_unit_cost=Decimal("12.50"),
        )
        requisition.status = Requisition.Status.SUBMITTED
        requisition.submitted_at = timezone.now()
        requisition.save()

        self.client.force_authenticate(self.head)
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(response.status_code, 200, response.data)
        item = response.data["items"][0]
        self.assertEqual(item["item_name"], "Whiteboard markers")
        self.assertEqual(item["unit"], "box")
        self.assertIsNone(item["catalogue_item"])
        self.assertEqual(Decimal(str(item["line_total"])), Decimal("50.00"))
        self.assertEqual(
            Decimal(str(response.data["estimated_total"])), Decimal("50.00")
        )

    def test_an_item_without_a_catalogue_item_or_a_name_is_refused_by_the_database(self):
        from django.db import IntegrityError, transaction

        requisition = self.make_requisition(with_items=False)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                RequisitionItem.objects.create(requisition=requisition, quantity=1)

    def test_the_item_prints_with_its_name(self):
        requisition = self.make_requisition(with_items=False)
        item = RequisitionItem.objects.create(
            requisition=requisition, custom_name="Whiteboard markers", quantity=4
        )
        self.assertEqual(str(item), "Whiteboard markers x 4")
        self.assertEqual(item.display_name, "Whiteboard markers")


class BudgetReservationAccountingTests(RequisitionTestBase):
    def setUp(self):
        super().setUp()
        today = organisation_today()
        self.year = FinancialYear.objects.create(
            name="Reservation year", start_date=today.replace(month=1, day=1),
            end_date=today.replace(month=12, day=31),
        )
        self.center = CostCenter.objects.create(
            name="Science budget", code="SCI-BUDGET", department=self.department,
        )
        BudgetAllocation.objects.create(
            cost_center=self.center, financial_year=self.year, amount="100.00",
        )

    def reserved_request(self):
        requisition = self.make_requisition()
        requisition.status = Requisition.Status.SUBMITTED
        requisition.submitted_at = timezone.now()
        requisition.budget_reserved_amount = Decimal("20.00")
        requisition.save()
        return requisition

    def test_reservation_is_committed_in_both_dashboards_while_later_stages_are_pending(self):
        from .budget import department_budget, finance_budget_dashboard, request_budget

        requisition = self.reserved_request()
        department = department_budget(self.department, self.year)
        finance = finance_budget_dashboard(year=self.year, department=self.department)
        self.assertEqual(department["pending"], Decimal("0.00"))
        self.assertEqual(department["committed"], Decimal("20.00"))
        self.assertEqual(department["available"], Decimal("80.00"))
        self.assertEqual(finance["summary"]["committed"], Decimal("20.00"))
        self.assertEqual(finance["monthly_spend"][organisation_today().month - 1]["committed"], Decimal("20.00"))
        self.assertEqual(request_budget(requisition)["available_after_request"], Decimal("80.00"))

    def test_final_approval_and_verification_do_not_double_count_the_reservation(self):
        from .budget import department_budget

        requisition = self.reserved_request()
        for request_status in (Requisition.Status.APPROVED, Requisition.Status.VERIFIED):
            requisition.status = request_status
            requisition.save()
            summary = department_budget(self.department, self.year)
            self.assertEqual(summary["available"], Decimal("80.00"))
            self.assertEqual(summary["committed"] + summary["spent"], Decimal("20.00"))

    def test_rejected_and_returned_requests_do_not_use_budget(self):
        from .budget import department_budget

        requisition = self.reserved_request()
        for request_status in (Requisition.Status.REJECTED, Requisition.Status.RETURNED_FOR_REVISION):
            requisition.status = request_status
            requisition.save()
            self.assertEqual(department_budget(self.department, self.year)["available"], Decimal("100.00"))

    def test_database_rejects_nonpositive_reservations(self):
        from django.db import IntegrityError, transaction

        requisition = self.make_requisition()
        for amount in ("0.00", "-0.01"):
            with self.subTest(amount=amount):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Requisition.objects.filter(pk=requisition.pk).update(budget_reserved_amount=amount)


class BudgetHolderApprovalSetup:
    make_requisition = RequisitionTestBase.make_requisition
    def setUp(self):
        super().setUp()
        RequisitionTestBase.setUp(self)
        self.holder = make_user("budget-holder")
        self.holder.groups.add(Group.objects.create(name="Budget Holder"))
        self.finance_user = make_user("budget-finance")
        self.finance_user.groups.add(Group.objects.create(name="Finance"))
        self.budget_level = ApprovalLevel.objects.create(name="Budget review", role="Budget Holder", order=10)
        self.finance_level = ApprovalLevel.objects.create(name="Finance review", role="Finance", order=1)
        self.route = WorkflowRoute.objects.create(name="Budget route", code="BUDGET", requisition_type="goods")
        WorkflowRouteStage.objects.create(route=self.route, name="Budget approval", order=1, approval_level=self.budget_level)
        WorkflowRouteStage.objects.create(route=self.route, name="Finance approval", order=2, approval_level=self.finance_level)
        today = organisation_today()
        self.year = FinancialYear.objects.create(
            name="Budget approval year", start_date=today.replace(month=1, day=1),
            end_date=today.replace(month=12, day=31),
        )
        self.center = CostCenter.objects.create(
            name="Science allocation", code="SCI-APPROVAL", department=self.department, owner=self.holder,
        )
        self.allocation = BudgetAllocation.objects.create(cost_center=self.center, financial_year=self.year, amount="100.00")

    def pending(self, **kwargs):
        requisition = self.make_requisition(**kwargs)
        self.client.force_authenticate(requisition.requester)
        response = self.client.post(f"{BASE}{requisition.pk}/submit/", format="json")
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        return requisition

    def decide(self, requisition, user=None, action="approve", **payload):
        actor = user or self.holder
        self.client.force_authenticate(actor)
        requisition.refresh_from_db()
        try:
            deciding_level = approval_level_for_user(actor, requisition) if action == "approve" else None
        except ValidationError:
            # Invalid routes must be exercised through the API's error response.
            deciding_level = None
        if (
            action == "approve"
            and is_finance_level(deciding_level)
        ):
            validation = self.client.post(
                f"{BASE}{requisition.pk}/finance-budget-validation/", format="json"
            )
            if validation.status_code not in (status.HTTP_200_OK, status.HTTP_201_CREATED):
                return validation
        return self.client.post(f"{BASE}{requisition.pk}/{action}/", payload, format="json")


class FinanceParallelReviewTests(BudgetHolderApprovalSetup, APITestCase):
    def setUp(self):
        super().setUp()
        self.route.stages.update(is_parallel=True)

    def finance_queue(self):
        self.client.force_authenticate(self.finance_user)
        return self.client.get(FINANCE_REVIEW_BASE)

    def finance_detail(self, requisition):
        self.client.force_authenticate(self.finance_user)
        return self.client.get(f"{FINANCE_REVIEW_BASE}{requisition.pk}/")

    def test_finance_history_includes_decisions_but_pending_queue_remains_actionable(self):
        waiting = self.pending()
        approved = self.pending()
        self.assertEqual(self.decide(approved, self.finance_user).status_code, 200)
        self.client.force_authenticate(self.finance_user)
        self.assertEqual(self.client.post(f'{FINANCE_REVIEW_BASE}{approved.pk}/return/', {'reason': 'This is no longer my stage.'}, format='json').status_code, 403)
        self.assertEqual(self.client.post(f'{FINANCE_REVIEW_BASE}{approved.pk}/reject/', {'reason': 'This is no longer my stage.'}, format='json').status_code, 403)
        returned = self.pending()
        self.client.force_authenticate(self.finance_user)
        response = self.client.post(f'{FINANCE_REVIEW_BASE}{returned.pk}/return/', {'reason': 'Please correct the budget details.'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        rejected = self.pending()
        self.client.force_authenticate(self.finance_user)
        response = self.client.post(f'{FINANCE_REVIEW_BASE}{rejected.pk}/reject/', {'reason': 'The costs cannot be supported.'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        returned_by_holder = self.pending()
        self.assertEqual(self.decide(returned_by_holder, self.holder, action='return', reason='Please correct this request.').status_code, 200)
        self.client.force_authenticate(self.finance_user)
        pending = self.client.get(FINANCE_REVIEW_BASE)
        self.assertEqual({row['id'] for row in pending.data['results']}, {waiting.pk})
        history = self.client.get(FINANCE_REVIEW_BASE, {'history': '1'})
        self.assertEqual(history.status_code, 200, history.data)
        outcomes = {row['id']: row['finance_outcome'] for row in history.data['results']}
        self.assertEqual(outcomes, {waiting.pk: 'In Review', approved.pk: 'Approved', returned.pk: 'Returned', rejected.pk: 'Rejected', returned_by_holder.pk: 'Returned'})
        self.assertEqual(self.client.get(f'{FINANCE_REVIEW_BASE}{returned.pk}/').status_code, 200)
        self.route.stages.update(is_parallel=False)
        unrelated = self.pending()
        self.assertEqual(self.decide(unrelated, self.holder, action='return', reason='Please correct this request.').status_code, 200)
        self.client.force_authenticate(self.finance_user)
        history = self.client.get(FINANCE_REVIEW_BASE, {'history': '1'})
        self.assertNotIn(unrelated.pk, [row['id'] for row in history.data['results']])
        self.assertEqual(self.client.get(f'{FINANCE_REVIEW_BASE}{unrelated.pk}/').status_code, 404)

    def test_configured_head_then_parallel_finance_and_holder_then_cfo(self):
        head_level = ApprovalLevel.objects.create(name='Head review', role='Department Head', order=0)
        cfo_level = ApprovalLevel.objects.create(name='CFO review', role='CFO', order=30)
        WorkflowRouteStage.objects.create(route=self.route, name='Department head', order=0, approval_level=head_level)
        WorkflowRouteStage.objects.create(route=self.route, name='CFO', order=3, approval_level=cfo_level)
        cfo = make_user('route-cfo')
        cfo.groups.add(Group.objects.create(name='CFO'))
        requisition = self.pending()
        for actor in (self.finance_user, self.holder, cfo):
            self.assertIsNone(approval_level_for_user(actor, requisition))
            self.client.force_authenticate(actor)
            self.assertNotIn(requisition.pk, [row['id'] for row in self.client.get('/api/requisitions/review/').data['results']])
        self.client.force_authenticate(cfo)
        self.assertNotIn(requisition.pk, [row['id'] for row in self.client.get('/api/requisitions/').data['results']])
        self.assertEqual(self.decide(requisition, self.department.head).status_code, 200)
        requisition.refresh_from_db()
        self.assertIsNotNone(approval_level_for_user(self.finance_user, requisition))
        self.assertIsNotNone(approval_level_for_user(self.holder, requisition))
        self.assertIsNone(approval_level_for_user(cfo, requisition))
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        requisition.refresh_from_db()
        self.assertIsNone(approval_level_for_user(cfo, requisition))
        self.assertEqual(self.decide(requisition, self.holder).status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level_id, cfo_level.pk)
        self.assertIsNotNone(approval_level_for_user(cfo, requisition))
        self.assertIsNone(approval_level_for_user(self.finance_user, requisition))

    def test_finance_validation_is_required_while_budget_holder_is_pending(self):
        requisition = self.pending()
        self.client.force_authenticate(self.finance_user)
        self.assertEqual(self.client.post(f"{BASE}{requisition.pk}/approve/", format="json").status_code, 400)
        self.assertFalse(requisition.reviews.exists())
        validation = self.client.post(f"{BASE}{requisition.pk}/finance-budget-validation/", format="json")
        self.assertEqual(validation.status_code, 201, validation.data)
        self.assertTrue(self.finance_detail(requisition).data["can_approve"])
        self.assertEqual(self.client.post(f"{BASE}{requisition.pk}/approve/", format="json").status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level_id, self.budget_level.pk)

    def test_both_branches_are_notified_and_shown_as_pending_on_submission(self):
        requisition = self.pending()
        self.client.force_authenticate(requisition.requester)
        tracking = self.client.get(f"{BASE}{requisition.pk}/tracking/")
        self.assertEqual(tracking.status_code, 200, tracking.data)
        self.assertEqual(len(tracking.data["approval_stages"]), 2)
        self.assertTrue(all(stage["is_parallel"] for stage in tracking.data["approval_stages"]))
        self.assertEqual({stage["state"] for stage in tracking.data["approval_stages"]}, {"current"})
        for user in (self.holder, self.finance_user):
            self.assertTrue(Notification.objects.filter(
                recipient=user, event=NotificationEvent.APPROVAL_REQUEST,
            ).exists())
        detail = self.finance_detail(requisition)
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual({row["id"] for row in detail.data["pending_approvers"]}, {self.holder.pk, self.finance_user.pk})
        self.assertEqual({row["state"] for row in detail.data["approval_stages"]}, {"current"})
        self.assertFalse(detail.data["approval_completes_workflow"])
        self.assertFalse(detail.data["can_approve"])
        self.assertTrue(detail.data["can_validate_budget"])
        self.assertEqual([row["id"] for row in self.finance_queue().data["results"]], [requisition.pk])

    def test_either_branch_can_approve_first_and_both_are_required(self):
        for first, second in ((self.finance_user, self.holder), (self.holder, self.finance_user)):
            with self.subTest(first=first.pk):
                requisition = self.pending()
                response = self.decide(requisition, first)
                self.assertEqual(response.status_code, 200, response.data)
                requisition.refresh_from_db()
                self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
                self.assertEqual(requisition.budget_reserved_amount, Decimal("20.00"))
                self.assertEqual(self.decide(requisition, first).status_code, 403)
                detail = self.finance_detail(requisition)
                states = {row["id"]: row["state"] for row in detail.data["approval_stages"]}
                self.assertEqual(states[self.finance_level.pk], "completed" if first == self.finance_user else "current")
                self.assertEqual(states[self.budget_level.pk], "completed" if first == self.holder else "current")
                response = self.decide(requisition, second)
                self.assertEqual(response.status_code, 200, response.data)
                requisition.refresh_from_db()
                self.assertEqual(requisition.status, Requisition.Status.APPROVED)
                self.assertEqual(requisition.budget_reserved_amount, Decimal("20.00"))
                self.assertEqual(RequisitionReview.objects.filter(requisition=requisition).count(), 2)
                self.assertEqual(AuditLog.objects.filter(object_id=str(requisition.pk), action=AuditLog.Action.APPROVE).count(), 2)

    def test_parallel_step_advances_once_to_the_next_sequential_stage(self):
        level = ApprovalLevel.objects.create(name="Procurement", role="Procurement", order=30)
        WorkflowRouteStage.objects.create(route=self.route, name="Processing", order=3, approval_level=level)
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level_id, self.budget_level.pk)
        self.assertEqual(self.decide(requisition).status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level_id, level.pk)
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

    def test_finance_queue_excludes_completed_branch_and_detail_retains_decisions(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        self.assertEqual(self.finance_queue().data["results"], [])
        detail = self.finance_detail(requisition)
        self.assertEqual(detail.status_code, 200)
        self.assertFalse(detail.data["can_approve"])
        self.assertEqual(len(detail.data["approval_stages"]), 2)

    def test_review_contains_existing_budget_requester_department_and_documents(self):
        requisition = self.pending()
        RequisitionAttachment.objects.create(
            requisition=requisition, file="requisitions/quote.pdf", original_name="quote.pdf", uploaded_by=self.user,
        )
        detail = self.finance_detail(requisition)
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["requester"], self.user.pk)
        self.assertEqual(detail.data["department"], self.department.pk)
        self.assertEqual(detail.data["attachments"][0]["original_name"], "quote.pdf")
        self.assertTrue(detail.data["department_budget"]["has_budget"])
        self.assertEqual(AuditLog.objects.filter(
            object_id=str(requisition.pk), actor=self.finance_user, action=AuditLog.Action.VIEW,
        ).count(), 1)

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_finance_endpoints_require_active_finance_access(self):
        requisition = self.pending()
        for user in (None, self.other_user, self.holder):
            self.client.force_authenticate(user)
            for url in (FINANCE_REVIEW_BASE, f"{FINANCE_REVIEW_BASE}{requisition.pk}/"):
                self.assertIn(self.client.get(url).status_code, (401, 403))
        self.finance_user.is_active = False
        self.finance_user.save()
        self.client.force_authenticate(self.finance_user)
        self.assertEqual(self.client.get(FINANCE_REVIEW_BASE).status_code, 403)

    def test_finance_cannot_approve_own_request_even_as_staff(self):
        self.finance_user.is_staff = True
        self.finance_user.save()
        requisition = self.pending(user=self.finance_user)
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 403)
        self.assertEqual(self.finance_queue().data["results"], [])

    def test_same_person_cannot_sign_both_parallel_branches(self):
        self.finance_user.groups.add(self.holder.groups.get())
        CostCenter.objects.create(
            name="Finance budget assignment", code="FIN-HOLDER", department=self.department, owner=self.finance_user,
        )
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 403)
        self.assertEqual(self.finance_queue().data["results"], [])
        self.assertEqual(self.decide(requisition).status_code, 200)

    def test_each_branch_uses_its_own_approval_limit(self):
        self.finance_level.approval_limit = Decimal("10.00")
        self.finance_level.save()
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 403)
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(RequisitionReview.objects.filter(requisition=requisition).count(), 1)

    def test_finance_approval_does_not_bypass_budget_checks(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        self.allocation.amount = Decimal("10.00")
        self.allocation.save()
        self.assertEqual(self.decide(requisition).status_code, 400)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.budget_reserved_amount, Decimal("20.00"))
        self.assertEqual(RequisitionReview.objects.filter(requisition=requisition).count(), 1)

    def test_finance_rejection_records_correct_branch_and_releases_reservation(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        response = self.decide(requisition, self.finance_user, action="reject", reason="Unjustified cost.")
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.REJECTED)
        self.assertIsNone(requisition.budget_reserved_amount)
        review = requisition.reviews.get(decision=RequisitionReview.Decision.REJECTED)
        self.assertEqual(review.level_id, self.finance_level.pk)
        self.assertEqual(self.decide(requisition).status_code, 400)

    def test_failed_audit_rolls_back_branch_review_and_reservation(self):
        requisition = self.pending()
        with patch("requisitions.views.record_audit", side_effect=RuntimeError("Audit unavailable")):
            with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                self.decide(requisition)
        requisition.refresh_from_db()
        self.assertIsNone(requisition.budget_reserved_amount)
        self.assertFalse(requisition.reviews.exists())

    def test_incomplete_parallel_configuration_is_rejected(self):
        self.route.stages.filter(approval_level=self.finance_level).update(is_parallel=False)
        requisition = self.make_requisition()
        response = self.client.post(f"{BASE}{requisition.pk}/submit/", format="json")
        self.assertEqual(response.status_code, 400)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.DRAFT)

    def test_finance_first_route_order_keeps_budget_holder_review_available(self):
        budget_stage = self.route.stages.get(approval_level=self.budget_level)
        finance_stage = self.route.stages.get(approval_level=self.finance_level)
        budget_stage.order = 3
        budget_stage.save()
        finance_stage.order = 1
        finance_stage.save()
        budget_stage.order = 2
        budget_stage.save()
        requisition = self.pending()
        self.client.force_authenticate(self.holder)
        self.assertEqual(self.client.get(f"{REVIEW_BASE}{requisition.pk}/").status_code, 200)
        self.assertEqual(self.client.get(REVIEW_BASE).data["count"], 1)
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)

    def test_return_history_records_the_holder_branch_when_finance_is_first(self):
        self.route.stages.filter(approval_level=self.budget_level).update(order=3)
        self.route.stages.filter(approval_level=self.finance_level).update(order=1)
        requisition = self.pending()
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)
        response = self.decide(requisition, action="return", reason="Correct the quantities.")
        self.assertEqual(response.status_code, 200, response.data)
        self.client.force_authenticate(self.user)
        history = self.client.get(f"{BASE}{requisition.pk}/approval-history/").data["history"]
        self.assertEqual(history[-1]["stage_id"], self.budget_level.pk)
        self.assertEqual(history[-1]["approver_id"], self.holder.pk)

    def test_return_and_resubmission_reset_both_branches_and_notifications(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        self.assertEqual(self.decide(requisition, action="return", reason="Revise the justification.").status_code, 200)
        # Finance already decided on this request, so it can still open it after the return.
        self.assertEqual(self.finance_detail(requisition).status_code, 200)
        Notification.objects.all().delete()
        self.client.force_authenticate(self.user)
        response = self.client.post(f"{BASE}{requisition.pk}/submit/", format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({row["id"] for row in response.data["pending_approvers"]}, {self.holder.pk, self.finance_user.pk})
        self.assertTrue(Notification.objects.filter(recipient=self.finance_user, event=NotificationEvent.APPROVAL_REQUEST).exists())
        self.assertEqual(self.finance_queue().data["count"], 1)
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)

    def test_history_records_finance_branch_instead_of_current_step_anchor(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        self.client.force_authenticate(self.user)
        response = self.client.get(f"{BASE}{requisition.pk}/approval-history/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["history"][0]["stage_id"], self.finance_level.pk)
        self.assertEqual(response.data["history"][0]["approver_id"], self.finance_user.pk)

    def test_queue_search_pagination_empty_results_and_invalid_page(self):
        first = self.pending()
        first.title = "Finance equipment"
        first.save(update_fields=["title"])
        second = self.pending()
        second.title = "Laboratory supplies"
        second.save(update_fields=["title"])
        self.client.force_authenticate(self.finance_user)
        response = self.client.get(FINANCE_REVIEW_BASE, {"search": "equipment", "page_size": 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], first.pk)
        self.assertEqual(self.client.get(FINANCE_REVIEW_BASE, {"search": "missing"}).data["results"], [])
        self.assertEqual(self.client.get(FINANCE_REVIEW_BASE, {"page": "bad"}).status_code, 404)

    def test_finance_role_aliases_use_the_existing_finance_access_policy(self):
        self.finance_user.groups.clear()
        self.finance_user.groups.add(Group.objects.create(name="Finance Officer"))
        requisition = self.pending()
        self.assertEqual(self.finance_queue().data["count"], 1)
        self.assertEqual(self.finance_detail(requisition).status_code, 200)
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)

    def test_unrelated_request_is_not_available_for_finance_review(self):
        self.route.stages.filter(approval_level=self.finance_level).delete()
        self.route.stages.update(is_parallel=False)
        requisition = self.pending()
        self.assertEqual(self.finance_queue().data["results"], [])
        self.assertEqual(self.finance_detail(requisition).status_code, 403)
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.VIEW).exists())

    def test_finance_queue_waits_until_prior_sequential_stage_completes(self):
        level = ApprovalLevel.objects.create(name="Department review", role="Department Head", order=0)
        WorkflowRouteStage.objects.create(route=self.route, name="Department review", order=0, approval_level=level)
        requisition = self.pending()
        self.assertEqual(self.finance_queue().data["results"], [])
        self.assertEqual(self.finance_detail(requisition).status_code, 403)
        self.assertEqual(self.decide(requisition, self.head).status_code, 200)
        self.assertEqual(self.finance_queue().data["count"], 1)
        for user in (self.holder, self.finance_user):
            self.assertTrue(Notification.objects.filter(recipient=user, event=NotificationEvent.APPROVAL_REQUEST).exists())

    def test_completed_parallel_decision_does_not_hide_a_later_finance_stage(self):
        level = ApprovalLevel.objects.create(name="Final financial review", role="Finance", order=30)
        WorkflowRouteStage.objects.create(route=self.route, name=level.name, order=3, approval_level=level)
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(self.finance_queue().data["count"], 1)
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)


@unittest.skipUnless(connection.vendor == "postgresql", "Verifies PostgreSQL parallel approval row locks.")
class ConcurrentFinanceParallelReviewTests(BudgetHolderApprovalSetup, APITransactionTestCase):
    def setUp(self):
        super().setUp()
        self.route.stages.update(is_parallel=True)

    def decide_together(self, requisition, users):
        self.client.force_authenticate(self.finance_user)
        validation = self.client.post(f"{BASE}{requisition.pk}/finance-budget-validation/", format="json")
        self.assertEqual(validation.status_code, 201, validation.data)
        barrier = Barrier(len(users))

        def confirm(user_id):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=user_id))
                barrier.wait(timeout=30)
                return client.post(f"{BASE}{requisition.pk}/approve/", format="json").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(users)) as executor:
            futures = [executor.submit(confirm, user.pk) for user in users]
            return sorted(future.result(timeout=60) for future in futures)

    def test_simultaneous_parallel_approvals_record_both_and_reserve_once(self):
        requisition = self.pending()
        self.assertEqual(self.decide_together(requisition, [self.holder, self.finance_user]), [200, 200])
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.APPROVED)
        self.assertEqual(requisition.budget_reserved_amount, Decimal("20.00"))
        self.assertEqual(requisition.reviews.count(), 2)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.APPROVE).count(), 2)
        self.assertEqual(Notification.objects.filter(recipient=self.user, title="Requisition approved").count(), 1)

    def test_simultaneous_finance_retries_cannot_complete_the_budget_branch(self):
        requisition = self.pending()
        self.assertEqual(self.decide_together(requisition, [self.finance_user, self.finance_user]), [200, 403])
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.budget_reserved_amount, Decimal("20.00"))
        self.assertEqual(requisition.reviews.count(), 1)


class BudgetHolderApprovalTests(BudgetHolderApprovalSetup, APITestCase):
    def test_route_correction_rolls_back_when_prior_approvals_are_missing(self):
        procurement = ApprovalLevel.objects.create(name='Procurement', role='Procurement Officer', order=50)
        cfo = ApprovalLevel.objects.create(name='CFO', role='Chief Financial Officer', order=51)
        proc_stage = WorkflowRouteStage.objects.create(route=self.route, name='Procurement', order=3, approval_level=procurement)
        cfo_stage = WorkflowRouteStage.objects.create(route=self.route, name='CFO', order=4, approval_level=cfo)
        requisition = self.pending()
        requisition.current_level = procurement
        requisition.save(update_fields=['current_level'])
        admin = make_user('route-check-admin')
        admin.is_staff = True
        admin.save()
        self.client.force_authenticate(admin)
        response = self.client.post(f'/api/workflow-routes/{self.route.pk}/correct-handoff/', {'remove_stage_ids': [proc_stage.pk, cfo_stage.pk]}, format='json')
        self.assertEqual(response.status_code, 400)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level_id, procurement.pk)
        self.assertEqual(self.route.stages.count(), 4)

    def test_admin_route_correction_releases_only_fully_approved_requests(self):
        procurement = ApprovalLevel.objects.create(name='Procurement', role='Procurement Officer', order=50)
        cfo = ApprovalLevel.objects.create(name='CFO', role='Chief Financial Officer', order=51)
        proc_stage = WorkflowRouteStage.objects.create(route=self.route, name='Procurement', order=3, approval_level=procurement)
        cfo_stage = WorkflowRouteStage.objects.create(route=self.route, name='CFO', order=4, approval_level=cfo)
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        waiting = self.pending()
        admin = make_user('route-correction-admin')
        admin.is_staff = True
        admin.save()
        self.client.force_authenticate(self.holder)
        denied = self.client.post(f'/api/workflow-routes/{self.route.pk}/correct-handoff/', {'remove_stage_ids': [proc_stage.pk, cfo_stage.pk]}, format='json')
        self.assertEqual(denied.status_code, 403)
        self.client.force_authenticate(admin)
        response = self.client.post(f'/api/workflow-routes/{self.route.pk}/correct-handoff/', {'remove_stage_ids': [proc_stage.pk, cfo_stage.pk]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.APPROVED)
        self.assertEqual(requisition.budget_reserved_amount, Decimal('20.00'))
        self.assertEqual(requisition.reviews.count(), 2)
        self.assertEqual(waiting.status, Requisition.Status.SUBMITTED)
        self.assertEqual(waiting.current_level_id, self.budget_level.pk)
        self.assertEqual(list(self.route.stages.values_list('approval_level_id', flat=True)), [self.budget_level.pk, self.finance_level.pk])

    def test_budget_holder_is_notified_and_approval_reserves_funds_before_finance(self):
        from .budget import department_budget

        requisition = self.pending()
        self.assertTrue(Notification.objects.filter(recipient=self.holder, event=NotificationEvent.APPROVAL_REQUEST).exists())
        self.assertFalse(Notification.objects.filter(recipient=self.head, event=NotificationEvent.APPROVAL_REQUEST).exists())
        response = self.decide(requisition)
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)
        self.assertEqual(requisition.budget_reserved_amount, Decimal("20.00"))
        self.assertEqual(department_budget(self.department, self.year)["available"], Decimal("80.00"))
        self.assertTrue(Notification.objects.filter(recipient=self.finance_user, event=NotificationEvent.APPROVAL_REQUEST).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.user, title="Approval stage updated").exists())
        review = RequisitionReview.objects.get(requisition=requisition)
        self.assertEqual(review.reviewer_id, self.holder.pk)
        self.assertEqual(review.level_id, self.budget_level.pk)
        audit = AuditLog.objects.get(action=AuditLog.Action.APPROVE)
        self.assertEqual(audit.actor_id, self.holder.pk)
        self.assertEqual(audit.changes["budget_reserved_amount"], {"from": None, "to": "20.00"})
        self.assertEqual(self.decide(requisition).status_code, 403)
        self.assertEqual(RequisitionReview.objects.filter(requisition=requisition).count(), 1)
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        self.assertEqual(department_budget(self.department, self.year)["available"], Decimal("80.00"))

    def test_exact_balance_is_allowed_and_next_request_cannot_use_reserved_funds(self):
        self.allocation.amount = Decimal("20.00")
        self.allocation.save()
        first = self.pending()
        second = self.pending()
        self.assertEqual(self.decide(first).status_code, 200)
        response = self.decide(second)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("department_budget", response.data)
        second.refresh_from_db()
        self.assertIsNone(second.budget_reserved_amount)
        self.assertEqual(second.current_level_id, self.budget_level.pk)

    def test_committed_and_spent_values_are_both_deducted_before_approval(self):
        committed = self.make_requisition()
        spent = self.make_requisition()
        for requisition, request_status in ((committed, Requisition.Status.APPROVED), (spent, Requisition.Status.VERIFIED)):
            requisition.status = request_status
            requisition.submitted_at = timezone.now()
            requisition.save()
        self.allocation.amount = Decimal("59.99")
        self.allocation.save()
        self.assertEqual(self.decide(self.pending()).status_code, 400)

    def test_insufficient_funds_make_no_decision_audit_or_notification(self):
        requisition = self.pending()
        self.allocation.amount = Decimal("19.99")
        self.allocation.save()
        notification_count = Notification.objects.count()
        audit_count = AuditLog.objects.count()
        response = self.decide(requisition)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(RequisitionReview.objects.exists())
        self.assertEqual(Notification.objects.count(), notification_count)
        self.assertEqual(AuditLog.objects.count(), audit_count)

    def test_no_allocation_no_financial_year_and_closed_year_block_approval(self):
        requisition = self.pending()
        self.year.is_closed = True
        self.year.save()
        self.assertEqual(self.decide(requisition).status_code, 400)
        self.year.is_closed = False
        self.year.save()
        self.allocation.delete()
        self.assertEqual(self.decide(requisition).status_code, 400)
        self.year.delete()
        self.assertEqual(self.decide(requisition).status_code, 400)
        requisition.refresh_from_db()
        self.assertIsNone(requisition.budget_reserved_amount)
        self.assertFalse(RequisitionReview.objects.exists())

    def test_budget_scope_is_owned_active_cost_centres_in_the_request_department(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, self.head).status_code, 403)
        self.other_user.groups.add(self.holder.groups.get())
        other = Department.objects.create(name="Other budget", code="OTHER-B")
        CostCenter.objects.create(name="Other allocation", code="OTHER-CC", department=other, owner=self.other_user)
        self.assertEqual(self.decide(requisition, self.other_user).status_code, 404)
        self.center.is_active = False
        self.center.save()
        # An inactive centre or department takes the request out of the holder's scope.
        self.assertEqual(self.decide(requisition).status_code, 404)
        self.center.is_active = True
        self.center.save()
        self.department.is_active = False
        self.department.save()
        self.assertEqual(self.decide(requisition).status_code, 404)

    def test_owner_without_budget_holder_role_and_inactive_user_cannot_approve(self):
        requisition = self.pending()
        self.center.owner = self.other_user
        self.center.save()
        self.assertEqual(self.decide(requisition, self.other_user).status_code, 403)
        self.center.owner = self.holder
        self.center.save()
        self.holder.is_active = False
        self.holder.save()
        self.assertEqual(self.decide(requisition).status_code, 403)

    def test_self_approval_is_blocked_including_staff(self):
        requisition = self.pending(user=self.holder)
        self.assertEqual(self.decide(requisition).status_code, 403)
        self.holder.is_staff = True
        self.holder.save()
        self.assertEqual(self.decide(requisition).status_code, 403)

    def test_budget_holder_cannot_approve_after_acting_at_another_stage(self):
        requisition = self.pending()
        prior_level = ApprovalLevel.objects.create(name="Earlier decision", role="Department Head", order=20)
        RequisitionReview.objects.create(
            requisition=requisition, reviewer=self.holder, level=prior_level,
            decision=RequisitionReview.Decision.APPROVED,
        )
        self.client.force_authenticate(self.holder)
        detail = self.client.get(f"{REVIEW_BASE}{requisition.pk}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertFalse(detail.data["can_approve"])
        self.assertEqual(self.decide(requisition).status_code, 403)
        self.assertEqual(requisition.reviews.count(), 1)

    def test_budget_holder_cannot_approve_the_later_finance_stage(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.holder.groups.add(self.finance_user.groups.get())
        self.assertEqual(self.decide(requisition, self.holder).status_code, 403)
        self.assertEqual(requisition.reviews.count(), 1)
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)

    def test_admin_cannot_bypass_configured_assigned_holder(self):
        admin = make_user("budget-admin")
        admin.is_staff = True
        admin.save()
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, admin).status_code, 403)
        self.holder.is_active = False
        self.holder.save()
        self.allocation.amount = Decimal("19.99")
        self.allocation.save()
        self.assertEqual(self.decide(requisition, admin).status_code, 403)
        self.allocation.amount = Decimal("20.00")
        self.allocation.save()
        self.assertEqual(self.decide(requisition, admin).status_code, 403)

    def test_authority_limits_missing_costs_and_invalid_routes_still_apply(self):
        requisition = self.pending()
        self.budget_level.approval_limit = Decimal("19.99")
        self.budget_level.save()
        self.assertEqual(self.decide(requisition).status_code, 403)
        self.budget_level.approval_limit = None
        self.budget_level.save()
        requisition.items.update(estimated_unit_cost=None)
        self.assertEqual(self.decide(requisition).status_code, 400)
        requisition.items.update(estimated_unit_cost="10.00")
        self.finance_level.is_active = False
        self.finance_level.save()
        self.assertEqual(self.decide(requisition).status_code, 400)
        requisition.refresh_from_db()
        self.assertIsNone(requisition.budget_reserved_amount)

    def test_legacy_authority_rules_cannot_skip_the_next_budget_workflow_stage(self):
        requisition = self.pending()
        requisition.workflow_route = None
        requisition.save()
        self.finance_level.order = 20
        self.finance_level.save()
        ApprovalRule.objects.create(name="Budget authority", level=self.budget_level, max_amount="1000.00")
        response = self.decide(requisition)
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)

    def test_rejecting_later_releases_reservation_with_reason_history_and_audit(self):
        from .budget import department_budget

        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        response = self.decide(requisition, self.finance_user, action="reject", reason="Funding withdrawn.")
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        self.assertIsNone(requisition.budget_reserved_amount)
        self.assertEqual(department_budget(self.department, self.year)["available"], Decimal("100.00"))
        self.assertEqual(requisition.rejection_reason, "Funding withdrawn.")
        self.assertEqual(RequisitionReview.objects.filter(requisition=requisition).count(), 2)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.REJECT, actor=self.finance_user).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.user, title="Requisition rejected").exists())

    def test_budget_holder_can_return_or_reject_at_their_stage_with_a_reason(self):
        for action in ("return", "reject"):
            with self.subTest(action=action):
                requisition = self.pending()
                self.assertEqual(self.decide(requisition, action=action).status_code, 400)
                self.assertEqual(self.decide(requisition, self.other_user, action=action, reason="No." ).status_code, 403)
                response = self.decide(requisition, action=action, reason="Correct the budget details.")
                self.assertEqual(response.status_code, 200, response.data)
                requisition.refresh_from_db()
                self.assertIsNone(requisition.current_level)
                self.assertIsNone(requisition.budget_reserved_amount)
                self.assertTrue(AuditLog.objects.filter(object_id=str(requisition.pk), action=AuditLog.Action.RETURN if action == "return" else AuditLog.Action.REJECT).exists())

    def test_budget_holder_rejection_requires_a_reason_and_notifies_the_requester(self):
        requisition = self.pending()
        for payload in ({}, {"reason": "   "}):
            response = self.decide(requisition, action="reject", **payload)
            self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Notification.objects.filter(recipient=self.user, title="Requisition rejected").exists())

        response = self.decide(requisition, action="reject", reason="Allocation no longer available.")
        self.assertEqual(response.status_code, 200, response.data)
        notice = Notification.objects.get(recipient=self.user, title="Requisition rejected")
        self.assertIn("Allocation no longer available.", notice.message)
        self.assertEqual(requisition.reviews.get().comment, "Allocation no longer available.")

    def test_return_and_resubmission_require_a_new_budget_check(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(self.decide(requisition, self.head, action="return", reason="Revise the request.").status_code, 403)
        self.assertEqual(self.decide(requisition, self.finance_user, action="return", reason="Revise the request.").status_code, 200)
        requisition.refresh_from_db()
        self.assertIsNone(requisition.budget_reserved_amount)
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.post(f"{BASE}{requisition.pk}/submit/", format="json").status_code, 200)
        self.allocation.amount = Decimal("19.99")
        self.allocation.save()
        self.assertEqual(self.decide(requisition).status_code, 400)

    def test_approval_audit_failure_rolls_back_reservation_decision_and_notifications(self):
        requisition = self.pending()
        count = Notification.objects.count()
        with patch("requisitions.views.record_audit", side_effect=RuntimeError("Audit failed")):
            with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                self.decide(requisition)
        requisition.refresh_from_db()
        self.assertIsNone(requisition.budget_reserved_amount)
        self.assertEqual(requisition.current_level_id, self.budget_level.pk)
        self.assertFalse(RequisitionReview.objects.exists())
        self.assertEqual(Notification.objects.count(), count)

    def test_rejection_and_return_audit_failure_keep_the_existing_reservation(self):
        for action in ("reject", "return"):
            with self.subTest(action=action):
                requisition = self.pending()
                self.assertEqual(self.decide(requisition).status_code, 200)
                count = Notification.objects.count()
                actor = self.finance_user
                with patch("requisitions.views.record_audit", side_effect=RuntimeError("Audit failed")):
                    with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                        self.decide(requisition, actor, action=action, reason="Changed.")
                requisition.refresh_from_db()
                self.assertEqual(requisition.budget_reserved_amount, Decimal("20.00"))
                self.assertEqual(requisition.current_level_id, self.finance_level.pk)
                self.assertEqual(Notification.objects.count(), count)
                
    def test_approval_records_the_comment_with_identity_and_time(self):
        requisition = self.pending()
        response = self.decide(requisition, comment="  Funds confirmed.  ")
        self.assertEqual(response.status_code, 200, response.data)
        review = RequisitionReview.objects.get(requisition=requisition)
        self.assertEqual(review.comment, "Funds confirmed.")
        self.assertEqual(review.reviewer, self.holder)
        self.assertIsNotNone(review.created_at)
        audit = AuditLog.objects.get(action=AuditLog.Action.APPROVE)
        self.assertIn("Comment: Funds confirmed.", audit.details)

    def test_approval_without_a_comment_still_works(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(RequisitionReview.objects.get().comment, "")

    def test_an_overlong_comment_is_refused_without_side_effects(self):
        requisition = self.pending()
        response = self.decide(requisition, comment="x" * 2001)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(RequisitionReview.objects.exists())
        requisition.refresh_from_db()
        self.assertIsNone(requisition.budget_reserved_amount)


class FinanceBudgetValidationTests(BudgetHolderApprovalSetup, APITestCase):
    def enter_finance_stage(self, requisition):
        response = self.decide(requisition)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)

    def validate_as_finance(self, requisition):
        self.client.force_authenticate(self.finance_user)
        return self.client.post(
            f"{BASE}{requisition.pk}/finance-budget-validation/", format="json"
        )

    def test_finance_must_validate_before_approving_and_success_records_audit(self):
        requisition = self.pending()
        self.enter_finance_stage(requisition)

        self.client.force_authenticate(self.finance_user)
        blocked = self.client.post(f"{BASE}{requisition.pk}/approve/", format="json")
        self.assertEqual(blocked.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(RequisitionReview.objects.filter(requisition=requisition).count(), 1)

        validation_response = self.validate_as_finance(requisition)
        self.assertEqual(validation_response.status_code, status.HTTP_201_CREATED)
        validation = FinanceBudgetValidation.objects.get(requisition=requisition)
        self.assertTrue(validation.is_sufficient)
        self.assertEqual(validation.validated_by, self.finance_user)
        self.assertEqual(validation.requested_amount, Decimal("20.00"))
        self.assertEqual(validation.available_amount, Decimal("100.00"))
        self.assertEqual(validation.submission_at, requisition.submitted_at)
        self.assertTrue(
            AuditLog.objects.filter(
                object_id=str(requisition.pk),
                details__icontains="Finance budget validation passed",
            ).exists()
        )

        approved = self.client.post(f"{BASE}{requisition.pk}/approve/", format="json")
        self.assertEqual(approved.status_code, status.HTTP_200_OK, approved.data)
        self.assertEqual(approved.data["status"], Requisition.Status.APPROVED)

    def test_insufficient_validation_is_recorded_and_can_be_retried_after_funding(self):
        requisition = self.pending()
        self.enter_finance_stage(requisition)
        self.allocation.amount = Decimal("10.00")
        self.allocation.save()

        insufficient = self.validate_as_finance(requisition)
        self.assertEqual(insufficient.status_code, status.HTTP_201_CREATED)
        self.assertFalse(insufficient.data["is_sufficient"])
        self.assertEqual(insufficient.data["available_amount"], "10.00")
        self.assertEqual(FinanceBudgetValidation.objects.filter(requisition=requisition).count(), 1)

        self.client.force_authenticate(self.finance_user)
        blocked = self.client.post(f"{BASE}{requisition.pk}/approve/", format="json")
        self.assertEqual(blocked.status_code, status.HTTP_400_BAD_REQUEST)

        self.allocation.amount = Decimal("100.00")
        self.allocation.save()
        successful = self.validate_as_finance(requisition)
        self.assertEqual(successful.status_code, status.HTTP_201_CREATED)
        self.assertTrue(successful.data["is_sufficient"])
        self.assertEqual(FinanceBudgetValidation.objects.filter(requisition=requisition).count(), 2)

    def test_non_finance_user_cannot_validate_the_finance_stage(self):
        requisition = self.pending()
        self.enter_finance_stage(requisition)
        self.client.force_authenticate(self.head)
        response = self.client.post(
            f"{BASE}{requisition.pk}/finance-budget-validation/", format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(FinanceBudgetValidation.objects.filter(requisition=requisition).exists())
        



class FinanceDecisionTests(BudgetHolderApprovalSetup, APITestCase):
    def finance_reject(self, requisition, reason="Funds not available."):
        self.client.force_authenticate(self.finance_user)
        return self.client.post(
            f"{FINANCE_REVIEW_BASE}{requisition.pk}/reject/",
            {"reason": reason},
            format="json",
        )

    def finance_return(self, requisition, reason="Revise the budget lines."):
        self.client.force_authenticate(self.finance_user)
        return self.client.post(
            f"{FINANCE_REVIEW_BASE}{requisition.pk}/return/",
            {"reason": reason},
            format="json",
        )

    def test_finance_reject_marks_requisition_rejected_with_reason(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        response = self.finance_reject(requisition)
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.REJECTED)
        self.assertEqual(requisition.rejection_reason, "Funds not available.")
        self.assertIsNone(requisition.budget_reserved_amount)
        review = requisition.reviews.get(decision=RequisitionReview.Decision.REJECTED)
        self.assertEqual(review.reviewer, self.finance_user)
        self.assertEqual(review.comment, "Funds not available.")
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.REJECT, actor=self.finance_user).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.user, title="Requisition rejected").exists())

    def test_finance_reject_requires_a_reason(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        response = self.finance_reject(requisition, reason="")
        self.assertEqual(response.status_code, 400)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

    def test_finance_return_marks_requisition_returned_with_reason(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        response = self.finance_return(requisition)
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.RETURNED_FOR_REVISION)
        self.assertEqual(requisition.return_reason, "Revise the budget lines.")
        self.assertIsNone(requisition.budget_reserved_amount)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.RETURN, actor=self.finance_user).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.user).exists())

    def test_finance_return_requires_a_reason(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        response = self.finance_return(requisition, reason="")
        self.assertEqual(response.status_code, 400)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

    def test_finance_cannot_decide_own_request(self):
        requisition = self.pending()
        requisition.requester = self.finance_user
        requisition.save(update_fields=["requester"])
        response = self.finance_reject(requisition)
        self.assertEqual(response.status_code, 403)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

    def test_finance_cannot_decide_before_its_stage(self):
        requisition = self.pending()
        self.assertEqual(self.finance_reject(requisition).status_code, 403)
        self.assertEqual(self.finance_return(requisition).status_code, 403)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

    def test_non_finance_user_cannot_use_finance_decision_endpoints(self):
        requisition = self.pending()
        self.client.force_authenticate(self.holder)
        response = self.client.post(
            f"{FINANCE_REVIEW_BASE}{requisition.pk}/reject/",
            {"reason": "Not finance."},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            f"{FINANCE_REVIEW_BASE}{requisition.pk}/return/",
            {"reason": "Not finance."},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

    def test_finance_cannot_decide_non_submitted_requisition(self):
        requisition = self.make_requisition()
        response = self.finance_reject(requisition)
        self.assertEqual(response.status_code, 404)
        response = self.finance_return(requisition)
        self.assertEqual(response.status_code, 404)
        
        

class FinanceDocumentVerificationTests(BudgetHolderApprovalSetup, APITestCase):
    LIST_URL = "/api/finance/document-verifications/"

    def finance_pending(self):
        requisition = self.pending()
        requisition.current_level = self.finance_level
        requisition.save(update_fields=["current_level"])
        return requisition

    def attach(self, requisition, name="invoice.pdf"):
        return RequisitionAttachment.objects.create(
            requisition=requisition,
            file=f"requisitions/{name}",
            original_name=name,
            uploaded_by=self.user,
        )

    def list_documents(self, status_filter=None):
        self.client.force_authenticate(self.finance_user)
        url = self.LIST_URL
        if status_filter:
            url += f"?status={status_filter}"
        return self.client.get(url)

    def decide_document(self, attachment, decision, comment="Documents checked."):
        self.client.force_authenticate(self.finance_user)
        return self.client.post(
            f"{self.LIST_URL}{attachment.pk}/decision/",
            {"decision": decision, "comment": comment},
            format="json",
        )

    def test_finance_can_list_pending_documents(self):
        requisition = self.finance_pending()
        attachment = self.attach(requisition)

        response = self.list_documents()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["id"], attachment.pk)

    def test_finance_can_filter_documents_by_status(self):
        requisition = self.finance_pending()
        pending = self.attach(requisition, "pending.pdf")
        verified = self.attach(requisition, "verified.pdf")
        verified.verification_status = RequisitionAttachment.VerificationStatus.VERIFIED
        verified.save(update_fields=["verification_status"])

        response = self.list_documents("pending")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            [row["id"] for row in response.data],
            [pending.pk],
        )

    def test_invalid_status_filter_is_rejected(self):
        response = self.list_documents("invalid")

        self.assertEqual(response.status_code, 400)

    def test_finance_can_verify_a_pending_document(self):
        requisition = self.finance_pending()
        attachment = self.attach(requisition)

        response = self.decide_document(
            attachment,
            RequisitionAttachment.VerificationStatus.VERIFIED,
        )

        self.assertEqual(response.status_code, 200, response.data)

        attachment.refresh_from_db()
        self.assertEqual(
            attachment.verification_status,
            RequisitionAttachment.VerificationStatus.VERIFIED,
        )
        self.assertEqual(attachment.reviewed_by, self.finance_user)
        self.assertIsNotNone(attachment.reviewed_at)
        self.assertEqual(
            attachment.verification_comment,
            "Documents checked.",
        )

    def test_finance_can_reject_a_document_with_a_reason(self):
        requisition = self.finance_pending()
        attachment = self.attach(requisition)

        response = self.decide_document(
            attachment,
            RequisitionAttachment.VerificationStatus.REJECTED,
            "Invoice amount does not match.",
        )

        self.assertEqual(response.status_code, 200, response.data)

        attachment.refresh_from_db()
        self.assertEqual(
            attachment.verification_status,
            RequisitionAttachment.VerificationStatus.REJECTED,
        )
        self.assertEqual(
            attachment.verification_comment,
            "Invoice amount does not match.",
        )
        self.assertEqual(attachment.reviewed_by, self.finance_user)

    def test_rejection_requires_a_comment(self):
        requisition = self.finance_pending()
        attachment = self.attach(requisition)

        response = self.decide_document(
            attachment,
            RequisitionAttachment.VerificationStatus.REJECTED,
            "",
        )

        self.assertEqual(response.status_code, 400)

        attachment.refresh_from_db()
        self.assertEqual(
            attachment.verification_status,
            RequisitionAttachment.VerificationStatus.PENDING,
        )

    def test_document_cannot_be_reviewed_twice(self):
        requisition = self.finance_pending()
        attachment = self.attach(requisition)

        first = self.decide_document(
            attachment,
            RequisitionAttachment.VerificationStatus.VERIFIED,
        )
        self.assertEqual(first.status_code, 200)

        second = self.decide_document(
            attachment,
            RequisitionAttachment.VerificationStatus.REJECTED,
            "Trying a second decision.",
        )
        self.assertEqual(second.status_code, 400)

    def test_non_finance_user_cannot_list_or_decide_documents(self):
        requisition = self.finance_pending()
        attachment = self.attach(requisition)

        self.client.force_authenticate(self.holder)

        listing = self.client.get(self.LIST_URL)
        self.assertEqual(listing.status_code, 403)

        decision = self.client.post(
            f"{self.LIST_URL}{attachment.pk}/decision/",
            {
                "decision": RequisitionAttachment.VerificationStatus.VERIFIED,
                "comment": "Not Finance.",
            },
            format="json",
        )
        self.assertEqual(decision.status_code, 403)

        attachment.refresh_from_db()
        self.assertEqual(
            attachment.verification_status,
            RequisitionAttachment.VerificationStatus.PENDING,
        )

    def test_fin_004_finance_document_scope_excludes_requests_before_finance(self):
        early = self.pending()
        current = self.finance_pending()
        approved, draft, returned = (self.make_requisition() for _ in range(3))
        for requisition, status_value in (
            (approved, Requisition.Status.APPROVED),
            (draft, Requisition.Status.DRAFT),
            (returned, Requisition.Status.RETURNED_FOR_REVISION),
        ):
            requisition.status = status_value
            requisition.save(update_fields=["status"])
        outside = [self.attach(request) for request in (early, draft, returned)]
        inside = [self.attach(request) for request in (current, approved)]

        response = self.list_documents()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({row["id"] for row in response.data}, {attachment.pk for attachment in inside})
        for attachment in outside:
            with self.subTest(status=attachment.requisition.status):
                response = self.decide_document(attachment, "verified")
                self.assertEqual(response.status_code, 404, response.data)
        for attachment in inside:
            response = self.decide_document(attachment, "verified")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(AuditLog.objects.filter(
                module="finance", action="update", object_type="requisitions.RequisitionAttachment",
                object_id=str(attachment.pk), actor=self.finance_user,
            ).exists())

    def test_fin_004_document_scope_includes_parallel_finance_and_current_round_approval(self):
        later_level = ApprovalLevel.objects.create(name="Procurement review", role="Procurement Officer", order=20)
        WorkflowRouteStage.objects.create(route=self.route, name="Procurement", order=3, approval_level=later_level)
        reviewed, stale = (self.pending() for _ in range(2))
        for requisition in (reviewed, stale):
            requisition.current_level = later_level
            requisition.save(update_fields=["current_level"])
        RequisitionReview.objects.create(
            requisition=reviewed, reviewer=self.finance_user, level=self.finance_level,
            decision=RequisitionReview.Decision.APPROVED,
        )
        with patch("django.utils.timezone.now", return_value=stale.submitted_at - timedelta(seconds=1)):
            RequisitionReview.objects.create(
                requisition=stale, reviewer=self.finance_user, level=self.finance_level,
                decision=RequisitionReview.Decision.APPROVED,
            )
        self.route.stages.filter(approval_level__in=[self.budget_level, self.finance_level]).update(is_parallel=True)
        parallel = self.pending()
        self.assertEqual(parallel.current_level, self.budget_level)
        reviewed_document, parallel_document, stale_document = [
            self.attach(requisition) for requisition in (reviewed, parallel, stale)
        ]

        response = self.list_documents()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({row["id"] for row in response.data}, {reviewed_document.pk, parallel_document.pk})
        self.assertEqual(self.decide_document(stale_document, "verified").status_code, 404)
        self.assertEqual(self.decide_document(parallel_document, "verified").status_code, 200)

    def test_fin_004_requester_cannot_decide_their_own_document(self):
        requisition = self.finance_pending()
        requisition.requester = self.finance_user
        requisition.save(update_fields=["requester"])
        attachment = self.attach(requisition)
        self.assertIn(attachment.pk, {row["id"] for row in self.list_documents().data})
        for decision in ("verified", "rejected"):
            response = self.decide_document(attachment, decision)
            self.assertEqual(response.status_code, 403, response.data)
            self.assertIn("own requisition", str(response.data))
        attachment.refresh_from_db()
        self.assertEqual(attachment.verification_status, "pending")
        self.assertFalse(AuditLog.objects.filter(module="finance", object_type="requisitions.RequisitionAttachment").exists())

    def test_fin_004_document_verification_denies_anonymous_and_wrong_roles(self):
        attachment = self.attach(self.finance_pending())
        denied = [None]
        for index, name in enumerate(("Supplier", "Store Manager", "General User", "Procurement Officer")):
            user = make_user(f"finance-document-denied-{index}")
            user.groups.add(Group.objects.get_or_create(name=name)[0])
            denied.append(user)
        for user in denied:
            with self.subTest(user=user):
                self.client.force_authenticate(user)
                self.assertEqual(self.client.get(self.LIST_URL).status_code, 403)
                response = self.client.post(f"{self.LIST_URL}{attachment.pk}/decision/", {"decision": "verified"}, format="json")
                self.assertEqual(response.status_code, 403, response.data)
        attachment.refresh_from_db()
        self.assertEqual(attachment.verification_status, "pending")


@unittest.skipUnless(connection.vendor == "postgresql", "Verifies PostgreSQL budget row locking.")
class ConcurrentBudgetApprovalTests(BudgetHolderApprovalSetup, APITransactionTestCase):
    def confirm_together(self, requisitions):
        barrier = Barrier(len(requisitions))

        def confirm(pk):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=self.holder.pk))
                barrier.wait(timeout=30)
                response = client.post(f"{BASE}{pk}/approve/", format="json")
                return response.status_code, response.data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(requisitions)) as executor:
            futures = [executor.submit(confirm, requisition.pk) for requisition in requisitions]
            return [future.result(timeout=60) for future in futures]

    def test_competing_requests_cannot_reserve_the_same_available_balance(self):
        from .budget import department_budget

        self.allocation.amount = Decimal("30.00")
        self.allocation.save()
        requisitions = [self.pending(), self.pending()]
        responses = self.confirm_together(requisitions)
        self.assertEqual(sorted(code for code, _ in responses), [200, 400], responses)
        self.assertEqual(RequisitionReview.objects.count(), 1)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.APPROVE).count(), 1)
        self.assertEqual(Requisition.objects.filter(budget_reserved_amount__isnull=False).count(), 1)
        self.assertEqual(department_budget(self.department, self.year)["available"], Decimal("10.00"))

    def test_repeated_confirmation_of_one_request_reserves_once_and_advances_once(self):
        from .budget import department_budget

        requisition = self.pending()
        responses = self.confirm_together([requisition, requisition])
        self.assertEqual(sorted(code for code, _ in responses), [200, 403], responses)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)
        self.assertEqual(requisition.budget_reserved_amount, Decimal("20.00"))
        self.assertEqual(RequisitionReview.objects.count(), 1)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.APPROVE).count(), 1)
        self.assertEqual(department_budget(self.department, self.year)["available"], Decimal("80.00"))


class BudgetHolderLegacyCommandTests(APITransactionTestCase):
    def test_dry_run_lists_legacy_records_using_only_read_queries(self):
        role, _ = Group.objects.get_or_create(name="Budget Holder")
        department = Department.objects.create(name="Legacy department", code="LEGACY")
        for code in ("LEGACY-A", "LEGACY-B"):
            holder = make_user(code)
            holder.groups.add(role)
            CostCenter.objects.create(name=code, code=code, department=department, owner=holder)
        requisition = Requisition.objects.create(
            requester=holder, department=department, title="Legacy request",
            status=Requisition.Status.SUBMITTED, submitted_at=timezone.now(),
        )
        report = ReportRun.objects.create(
            report_type=ReportType.DEPARTMENT_SPENDING, title="Legacy spending", generated_by=holder,
        )

        def require_read_only(execute, sql, params, many, context):
            self.assertIn(sql.split()[0].upper(), {"SELECT", "SET"}, sql)
            return execute(sql, params, many, context)

        output = StringIO()
        with connection.execute_wrapper(require_read_only):
            call_command("check_budget_holder_legacy", stdout=output)

        summary = output.getvalue()
        self.assertTrue(summary.startswith("DRY RUN"))
        self.assertIn(f"#{requisition.pk} | Legacy department | LEGACY-A", summary)
        self.assertIn(f"#{report.pk} | department_spending |", summary)


class BudgetHolderReviewApiTests(BudgetHolderApprovalSetup, APITestCase):
    def test_review_queue_is_scoped_and_exposes_current_stage_permissions(self):
        mine = self.pending()
        self.pending(user=self.holder)
        other_department = Department.objects.create(name="Unassigned budget", code="UNASSIGNED")
        outside = self.pending()
        outside.department = other_department
        outside.save()
        future = self.pending()
        future.current_level = self.finance_level
        future.save()
        self.client.force_authenticate(self.holder)
        response = self.client.get(REVIEW_BASE)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item["id"] for item in response.data["results"]], [mine.pk])
        self.assertTrue(response.data["results"][0]["can_review"])
        self.assertIsNone(response.data["results"][0]["budget_reserved_amount"])

    def test_approved_and_rejected_decisions_remain_visible_without_being_actionable(self):
        requisition = self.pending()
        rejected = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(self.decide(rejected, action="reject", reason="Not funded.").status_code, 200)
        self.client.force_authenticate(self.holder)
        response = self.client.get(REVIEW_BASE)
        rows = {row["id"]: row for row in response.data["results"]}
        self.assertEqual(set(rows), {requisition.pk, rejected.pk})
        self.assertFalse(rows[requisition.pk]["can_review"])
        self.assertFalse(rows[rejected.pk]["can_review"])
        self.assertEqual(rows[requisition.pk]["budget_reserved_amount"], "20.00")
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        self.client.force_authenticate(self.holder)
        rows = {row["id"]: row for row in self.client.get(REVIEW_BASE).data["results"]}
        self.assertEqual(rows[requisition.pk]["status"], Requisition.Status.APPROVED)

    def test_review_detail_includes_budget_impact_and_preserves_configured_next_stage(self):
        requisition = self.pending()
        ApprovalRule.objects.create(name="Budget authority", level=self.budget_level, max_amount="1000.00")
        self.client.force_authenticate(self.holder)
        response = self.client.get(f"{REVIEW_BASE}{requisition.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["can_review"])
        self.assertTrue(response.data["can_approve"])
        self.assertFalse(response.data["approval_completes_workflow"])
        self.assertEqual(response.data["department_budget"]["available"], "100.00")
        self.assertEqual(response.data["department_budget"]["available_after_request"], "80.00")

    def test_review_uses_the_configured_holder_approval_limit(self):
        requisition = self.pending()
        self.budget_level.approval_limit = Decimal("19.99")
        self.budget_level.save(update_fields=["approval_limit"])
        self.client.force_authenticate(self.holder)
        response = self.client.get(f"{REVIEW_BASE}{requisition.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["can_approve"])
        self.assertTrue(response.data["can_return"])
        self.assertEqual(self.decide(requisition).status_code, 403)

    def test_insufficient_or_closed_budget_disables_detail_approval(self):
        requisition = self.pending()
        self.client.force_authenticate(self.holder)
        self.allocation.amount = Decimal("19.99")
        self.allocation.save()
        self.assertFalse(self.client.get(f"{REVIEW_BASE}{requisition.pk}/").data["can_approve"])
        self.allocation.amount = Decimal("100.00")
        self.allocation.save()
        self.year.is_closed = True
        self.year.save()
        self.assertFalse(self.client.get(f"{REVIEW_BASE}{requisition.pk}/").data["can_approve"])

    def test_unassigned_budget_holder_cannot_open_another_departments_review(self):
        requisition = self.pending()
        self.other_user.groups.add(self.holder.groups.get())
        self.client.force_authenticate(self.other_user)
        self.assertEqual(self.client.get(f"{REVIEW_BASE}{requisition.pk}/").status_code, 404)
        self.assertEqual(self.client.get(REVIEW_BASE).data["results"], [])

    def test_existing_budget_endpoint_defaults_to_the_holders_only_assigned_department(self):
        self.client.force_authenticate(self.holder)
        response = self.client.get(BUDGET_BASE)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["department"]["id"], self.department.pk)
        self.assertEqual(response.data["available"], "100.00")
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        response = self.client.get(BUDGET_BASE)
        self.assertEqual(response.data["committed"], "20.00")
        self.assertEqual(response.data["pending"], "0.00")
        self.assertEqual(response.data["available"], "80.00")

    def test_multiple_budget_scopes_require_a_department_and_reject_unassigned_departments(self):
        other = Department.objects.create(name="Second budget", code="SECOND")
        outside = Department.objects.create(name="Outside budget", code="OUTSIDE")
        CostCenter.objects.create(name="Second budget centre", code="SECOND-CC", department=other, owner=self.holder)
        self.client.force_authenticate(self.holder)
        self.assertEqual(self.client.get(BUDGET_BASE).status_code, 400)
        response = self.client.get(BUDGET_BASE, {"department": other.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["department"]["id"], other.pk)
        self.assertEqual(self.client.get(BUDGET_BASE, {"department": outside.pk}).status_code, 403)
        self.assertEqual(self.client.get(BUDGET_BASE, {"department": "bad"}).status_code, 400)

    def test_budget_dashboard_excludes_unowned_and_inactive_centres(self):
        other = CostCenter.objects.create(
            name="Other allocation", code="OTHER-ALLOC", department=self.department, owner=self.other_user,
        )
        inactive = CostCenter.objects.create(
            name="Inactive allocation", code="INACTIVE-ALLOC", department=self.department,
            owner=self.holder, is_active=False,
        )
        for centre in (other, inactive):
            BudgetAllocation.objects.create(cost_center=centre, financial_year=self.year, amount="500.00")
        self.pending()
        self.client.force_authenticate(self.holder)
        response = self.client.get(BUDGET_BASE)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["allocated"], "100.00")
        self.assertEqual(response.data["pending"], "0.00")
        self.assertEqual([row["id"] for row in response.data["cost_centers"]], [self.center.pk])

    def test_holder_can_list_assigned_departments_with_their_budget_totals(self):
        second = Department.objects.create(name="Second budget", code="BH-SECOND")
        centre = CostCenter.objects.create(
            name="Second allocation", code="BH-SECOND-CC", department=second, owner=self.holder,
        )
        BudgetAllocation.objects.create(cost_center=centre, financial_year=self.year, amount="200.00")
        outside = CostCenter.objects.create(
            name="Other allocation", code="BH-OTHER-CC", department=second, owner=self.other_user,
        )
        BudgetAllocation.objects.create(cost_center=outside, financial_year=self.year, amount="1000.00")
        self.client.force_authenticate(self.holder)
        response = self.client.get("/api/budget-holder/budget-overview/", {"financial_year": self.year.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["allocated"], "300.00")
        self.assertEqual(response.data["available"], "300.00")
        self.assertEqual(
            {row["department"]["id"]: row["allocated"] for row in response.data["departments"]},
            {self.department.pk: "100.00", second.pk: "200.00"},
        )
        self.client.force_authenticate(self.finance_user)
        self.assertEqual(self.client.get("/api/budget-holder/budget-overview/").status_code, 403)

    def test_returned_requests_are_private_until_resubmitted(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, action="return", reason="Revise costs.").status_code, 200)
        self.client.force_authenticate(self.holder)
        self.assertEqual(self.client.get(REVIEW_BASE).data["results"], [])
        self.assertEqual(self.client.get(f"{REVIEW_BASE}{requisition.pk}/").status_code, 404)

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_anonymous_cannot_read_or_decide_even_in_open_access_mode(self):
        requisition = self.pending()
        self.client.force_authenticate(None)
        for url in (REVIEW_BASE, BUDGET_BASE, f"{REVIEW_BASE}{requisition.pk}/"):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(f"{BASE}{requisition.pk}/approve/").status_code, 403)

    def test_client_cannot_set_or_change_a_reservation(self):
        requisition = self.make_requisition(user=self.head)
        self.client.force_authenticate(self.head)
        response = self.client.patch(f"{BASE}{requisition.pk}/", {"budget_reserved_amount": "99.00"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        self.assertIsNone(requisition.budget_reserved_amount)


    def test_current_stage_permissions_are_consistent_on_existing_list_and_detail_endpoints(self):
        requisition = self.pending()
        self.client.force_authenticate(self.holder)
        self.assertTrue(self.client.get(f"{BASE}{requisition.pk}/").data["can_review"])
        rows = {row["id"]: row for row in self.client.get(BASE).data["results"]}
        self.assertTrue(rows[requisition.pk]["can_review"])
        response = self.decide(requisition)
        self.assertFalse(response.data["can_review"])
        self.client.force_authenticate(self.finance_user)
        self.assertTrue(self.client.get(f"{BASE}{requisition.pk}/").data["can_review"])
        
        
    def test_budget_holder_can_view_the_history_of_a_request_they_rejected(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition, action="reject", reason="Not funded.").status_code, 200)
        self.client.force_authenticate(self.holder)
        response = self.client.get(f"{BASE}{requisition.pk}/approval-history/")
        self.assertEqual(response.status_code, 200, response.data)
        entry = response.data["history"][0]
        self.assertEqual(entry["action"], AuditLog.Action.REJECT)
        self.assertEqual(entry["approver_id"], self.holder.pk)
        self.assertIn("Not funded.", entry["details"])
        self.assertIsNotNone(entry["timestamp"])

    def test_department_head_can_view_the_history_of_a_request_they_review(self):
        requisition = self.pending()
        self.client.force_authenticate(self.head)
        self.assertEqual(self.client.get(f"{BASE}{requisition.pk}/approval-history/").status_code, 200)

    def test_an_unassigned_budget_holder_cannot_view_the_history(self):
        requisition = self.pending()
        self.other_user.groups.add(self.holder.groups.get())
        self.client.force_authenticate(self.other_user)
        self.assertEqual(self.client.get(f"{BASE}{requisition.pk}/approval-history/").status_code, 404)


class BudgetReservationBackfillTests(BudgetHolderApprovalSetup, APITestCase):
    def backfill(self):
        from importlib import import_module
        from django.db.migrations.executor import MigrationExecutor

        migration = import_module("requisitions.migrations.0016_backfill_pending_budget_reservations")
        historical_apps = MigrationExecutor(connection).loader.project_state(
            [("requisitions", "0015_requisition_budget_reservation")]
        ).apps
        migration.backfill_pending_reservations(historical_apps, connection.schema_editor())

    def previous_approval(self, requisition, level=None):
        RequisitionReview.objects.create(
            requisition=requisition, reviewer=self.holder,
            level=level or self.budget_level, decision=RequisitionReview.Decision.APPROVED,
        )
        requisition.current_level = self.finance_level
        requisition.save()

    def test_existing_budget_approval_reserves_funds_without_repeating_the_decision(self):
        from .budget import department_budget

        requisition = self.pending()
        self.previous_approval(requisition)
        notifications = Notification.objects.count()
        audits = AuditLog.objects.count()
        self.backfill()
        self.backfill()
        requisition.refresh_from_db()
        self.assertEqual(requisition.budget_reserved_amount, Decimal("20.00"))
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)
        self.assertEqual(RequisitionReview.objects.count(), 1)
        self.assertEqual(Notification.objects.count(), notifications)
        self.assertEqual(AuditLog.objects.count(), audits)
        self.assertEqual(department_budget(self.department, self.year)["available"], Decimal("80.00"))

    def test_unapproved_previous_round_and_incomplete_requests_are_not_backfilled(self):
        from datetime import timedelta

        unapproved = self.pending()
        previous_round = self.pending()
        self.previous_approval(previous_round)
        previous_round.submitted_at = timezone.now() + timedelta(seconds=1)
        previous_round.save()
        other_stage = self.pending()
        self.previous_approval(other_stage, self.finance_level)
        incomplete = self.pending()
        self.previous_approval(incomplete)
        incomplete.items.update(estimated_unit_cost=None)
        self.backfill()
        for requisition in (unapproved, previous_round, other_stage, incomplete):
            requisition.refresh_from_db()
            self.assertIsNone(requisition.budget_reserved_amount)

    def test_existing_reservations_and_final_decisions_are_not_rewritten(self):
        reserved = self.pending()
        self.previous_approval(reserved)
        reserved.budget_reserved_amount = Decimal("20.00")
        reserved.save()
        approved = self.pending()
        self.previous_approval(approved)
        approved.status = Requisition.Status.APPROVED
        approved.save()
        self.backfill()
        reserved.refresh_from_db()
        approved.refresh_from_db()
        self.assertEqual(reserved.budget_reserved_amount, Decimal("20.00"))
        self.assertIsNone(approved.budget_reserved_amount)
        self.assertEqual(approved.status, Requisition.Status.APPROVED)


class PaymentRecordModelTests(RequisitionTestBase):
    def record(self, requisition=None, **overrides):
        values = {
            "requisition": requisition or self.make_requisition(),
            "supplier_name": "Test supplier", "amount": "20.00", "currency": "UGX",
            "payment_date": organisation_today(), "payment_method": "bank_transfer",
            "transaction_reference": "BANK-001", "evidence": "payments/test.pdf",
            "evidence_original_name": "receipt.pdf", "evidence_sha256": "a" * 64,
            "confirmed_by": self.head,
        }
        values.update(overrides)
        return RequisitionPayment.objects.create(**values)

    def test_payments_link_to_procurement_without_changing_workflow_state(self):
        requisition = self.make_requisition()
        record = self.record(requisition)
        self.assertEqual(record.procurement_reference, f"REQ-{requisition.pk:04d}")
        self.assertEqual(record.status, "CONFIRMED")
        requisition.refresh_from_db()
        self.assertEqual(requisition.payment_status, "UNPAID")
        self.assertEqual(requisition.status, "DRAFT")

    def test_database_rejects_invalid_payment_values(self):
        from django.db import IntegrityError, transaction

        for values in ({"amount": "0"}, {"amount": "-0.01"}, {"currency": "USD"},
                       {"status": "PENDING"}, {"transaction_reference": ""},
                       {"evidence": ""}, {"payment_method": "unknown"}):
            with self.subTest(values=values), self.assertRaises(IntegrityError), transaction.atomic():
                self.record(**values)

    def test_transaction_references_are_unique_across_case_and_requests(self):
        from django.db import IntegrityError, transaction

        self.record()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.record(transaction_reference="bank-001")

    def test_payment_records_protect_the_procurement_link_and_confirmer(self):
        from django.db.models.deletion import ProtectedError

        record = self.record()
        with self.assertRaises(ProtectedError):
            record.requisition.delete()
        with self.assertRaises(ProtectedError):
            self.head.delete()

    def test_payment_financial_status_has_a_database_constraint(self):
        from django.db import IntegrityError, transaction

        requisition = self.make_requisition()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Requisition.objects.filter(pk=requisition.pk).update(payment_status="OTHER")


class PaymentConfirmationTests(RequisitionTestBase):
    url = '/api/finance/payments/confirm/'

    def setUp(self):
        RequisitionTestBase.setUp(self)
        from django.core.files.storage import FileSystemStorage
        self.receipts = tempfile.TemporaryDirectory()
        self.addCleanup(self.receipts.cleanup)
        storage_patch = patch.object(RequisitionPayment._meta.get_field('evidence'), 'storage', FileSystemStorage(location=self.receipts.name))
        storage_patch.start()
        self.addCleanup(storage_patch.stop)
        self.finance = make_user('payment-finance')
        self.finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        self.client.force_authenticate(self.finance)
        self.req = self.make_requisition()
        self.req.status = Requisition.Status.APPROVED
        self.req.budget_reserved_amount = Decimal('20.00')
        self.req.save()

    def payment_data(self, **overrides):
        data = dict(procurement_reference=f'REQ-{self.req.pk:04d}', supplier_name='Supplier',
                    amount='20.00', currency='UGX', payment_date=str(organisation_today()),
                    payment_method='bank_transfer', transaction_reference='BANK-001',
                    evidence=pdf('receipt.pdf'), notes='Completed transfer')
        data.update(overrides)
        return data

    def confirm(self, **overrides):
        return self.client.post(self.url, self.payment_data(**overrides), format='multipart')

    def test_full_payment_updates_financial_status_and_preserves_workflow(self):
        response = self.confirm()
        self.assertEqual(response.status_code, 201, response.data)
        self.req.refresh_from_db()
        self.assertEqual(self.req.payment_status, 'PAID')
        self.assertEqual(self.req.status, 'APPROVED')
        self.assertEqual(self.req.budget_reserved_amount, Decimal('20'))
        payment = RequisitionPayment.objects.get()
        self.assertEqual(payment.confirmed_by, self.finance)
        self.assertTrue(payment.evidence.storage.exists(payment.evidence.name))
        self.assertEqual(AuditLog.objects.count(), 2)
        self.assertEqual(Notification.objects.count(), 1)
        self.assertNotIn('evidence', response.data)
        self.assertNotIn('evidence_sha256', response.data)

    def test_partial_payments_then_settlement(self):
        self.assertEqual(self.confirm(amount='7.00').status_code, 201)
        self.req.refresh_from_db()
        self.assertEqual(self.req.payment_status, 'PARTIALLY_PAID')
        self.assertEqual(self.confirm(amount='14.00', transaction_reference='BANK-002').status_code, 400)
        self.assertEqual(self.confirm(amount='13.00', transaction_reference='BANK-002').status_code, 201)
        self.req.refresh_from_db()
        self.assertEqual(self.req.payment_status, 'PAID')
        self.assertEqual(RequisitionPayment.objects.count(), 2)

    def test_identical_retry_returns_original_without_side_effects(self):
        first = self.confirm()
        retry = self.confirm(transaction_reference='bank-001')
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data['id'], first.data['id'])
        self.assertEqual(RequisitionPayment.objects.count(), 1)
        self.assertEqual(AuditLog.objects.count(), 2)
        self.assertEqual(Notification.objects.count(), 1)

    def test_conflicting_reference_is_rejected(self):
        self.confirm(amount='10.00')
        for fields in ({'amount': '9.00'}, {'supplier_name': 'Another'},
                       {'notes': 'Changed'}, {'evidence': pdf(content=b'%PDF-different')}):
            with self.subTest(fields=fields):
                self.assertEqual(self.confirm(**fields).status_code, 409)
        self.assertEqual(RequisitionPayment.objects.count(), 1)

    def test_approval_is_required(self):
        for state in ('DRAFT', 'SUBMITTED', 'REJECTED', 'RETURNED_FOR_REVISION'):
            self.req.status = state
            self.req.save()
            with self.subTest(state=state):
                self.assertEqual(self.confirm().status_code, 400)
        self.assertFalse(RequisitionPayment.objects.exists())

    def test_invalid_payment_fields(self):
        invalid = [dict(amount='0'), dict(amount='-1'), dict(amount='20.01'),
                   dict(currency='USD'), dict(payment_method='invalid'),
                   dict(transaction_reference=' '), dict(procurement_reference='PO-001'),
                   dict(procurement_reference='REQ-0'), dict(procurement_reference='REQ-99999999999999999999'),
                   dict(payment_date=str(organisation_today() + timedelta(days=1)))]
        for fields in invalid:
            with self.subTest(fields=fields):
                self.assertEqual(self.confirm(**fields).status_code, 400)
        self.assertFalse(RequisitionPayment.objects.exists())

    def test_unknown_requisition(self):
        self.assertEqual(self.confirm(procurement_reference='REQ-999999').status_code, 404)

    def test_incomplete_costs_cannot_be_paid(self):
        self.req.items.update(estimated_unit_cost=None)
        self.assertEqual(self.confirm().status_code, 400)

    def test_invalid_evidence(self):
        for upload in (pdf(content=b'not a pdf'), pdf('receipt.exe'), pdf(content=b''),
                       SimpleUploadedFile('receipt.pdf', b'%PDF-test', content_type='image/png'),
                       pdf(content=b'%PDF-' + b'x' * (10 * 1024 * 1024))):
            with self.subTest(name=upload.name):
                self.assertEqual(self.confirm(evidence=upload).status_code, 400)
        self.assertFalse(RequisitionPayment.objects.exists())

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_finance_permissions_are_required_even_in_open_access(self):
        for user in (None, self.user):
            self.client.force_authenticate(user)
            self.assertIn(self.confirm().status_code, (401, 403))
            self.assertIn(self.client.get('/api/finance/payments/').status_code, (401, 403))
        self.finance.is_active = False
        self.finance.save()
        self.client.force_authenticate(self.finance)
        self.assertEqual(self.confirm().status_code, 403)

    def test_own_request_cannot_be_confirmed_even_by_staff(self):
        self.finance.is_staff = True
        self.finance.save()
        self.req.requester = self.finance
        self.req.save()
        self.assertEqual(self.confirm().status_code, 403)

    def test_audit_failure_rolls_back_payment_status_and_receipt(self):
        from pathlib import Path
        with patch('requisitions.services.record_audit', side_effect=RuntimeError('audit unavailable')):
            with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                self.confirm()
        self.req.refresh_from_db()
        self.assertEqual(self.req.payment_status, 'UNPAID')
        self.assertFalse(RequisitionPayment.objects.exists())
        self.assertFalse(list(Path(self.receipts.name).rglob('*.pdf')))
        self.assertFalse(Notification.objects.exists())

    def test_notification_failure_rolls_back_audits_and_payment(self):
        with patch('requisitions.services.notify_user', side_effect=RuntimeError('notification unavailable')):
            with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                self.confirm()
        self.assertFalse(RequisitionPayment.objects.exists())
        self.assertFalse(AuditLog.objects.exists())

    def test_finance_can_read_private_evidence_and_immutable_records(self):
        result = self.confirm()
        pk = result.data['id']
        detail = f'/api/finance/payments/{pk}/'
        listing = self.client.get(f'/api/finance/payments/?requisition={self.req.pk}')
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual(listing.data['count'], 1)
        self.assertEqual(self.client.get(detail).status_code, 200)
        self.assertEqual(self.client.patch(detail, {}).status_code, 405)
        self.assertEqual(self.client.delete(detail).status_code, 405)
        evidence = self.client.get(f'{detail}evidence/')
        self.assertEqual(evidence.status_code, 200)
        self.assertEqual(evidence['Cache-Control'], 'private, no-store')
        self.assertEqual(b''.join(evidence.streaming_content), b'%PDF-1.4 test document')
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.assertEqual(self.client.get(f'{detail}evidence/').status_code, 403)

    def test_invalid_list_filters(self):
        for query in ('page=0', 'page_size=101', 'requisition=bad'):
            self.assertEqual(self.client.get('/api/finance/payments/?' + query).status_code, 400)

    def test_requisition_exposes_read_only_financial_summary(self):
        from .serializers import RequisitionSerializer
        self.confirm(amount='8.00')
        self.req.refresh_from_db()
        data = RequisitionSerializer(self.req).data
        self.assertEqual(data['payment_status'], 'PARTIALLY_PAID')
        self.assertEqual(data['payment_totals'], {'approved_amount': '20.00', 'paid_amount': '8.00', 'outstanding_amount': '12.00'})
        serializer = RequisitionSerializer(self.req, data={'payment_status': 'PAID'}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn('payment_status', serializer.validated_data)


@unittest.skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
class PaymentConcurrencyTests(APITransactionTestCase):
    make_requisition = RequisitionTestBase.make_requisition
    payment_data = PaymentConfirmationTests.payment_data
    url = PaymentConfirmationTests.url

    setUp = PaymentConfirmationTests.setUp

    def race(self, overrides):
        barrier = Barrier(2)
        def worker(fields):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=self.finance.pk))
                data = self.payment_data(**fields)
                barrier.wait(timeout=15)
                return client.post(self.url, data, format='multipart').status_code
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return sorted(pool.map(worker, overrides))

    def test_competing_partial_payments_cannot_overpay(self):
        self.assertEqual(self.race([{'amount': '15.00', 'transaction_reference': 'A'}, {'amount': '15.00', 'transaction_reference': 'B'}]), [201, 400])
        self.assertEqual(RequisitionPayment.objects.count(), 1)
        self.req.refresh_from_db()
        self.assertEqual(self.req.payment_status, 'PARTIALLY_PAID')

    def test_simultaneous_retry_records_one_payment(self):
        self.assertEqual(self.race([{}, {}]), [200, 201])
        self.assertEqual(RequisitionPayment.objects.count(), 1)
        self.assertEqual(AuditLog.objects.count(), 2)

    def test_same_transaction_cannot_pay_different_requests(self):
        other = self.make_requisition()
        other.status = Requisition.Status.APPROVED
        other.save()
        self.assertEqual(self.race([{}, {'procurement_reference': f'REQ-{other.pk}'}]), [201, 409])
        self.assertEqual(RequisitionPayment.objects.count(), 1)


class BudgetHolderReturnTests(BudgetHolderApprovalSetup, APITestCase):
    """Exercise the shared return endpoint with real Budget Holder assignments."""

    def return_request(self, requisition, **payload):
        return self.decide(requisition, action='return', **payload)

    def return_audits(self, requisition):
        return AuditLog.objects.filter(
            module='requisitions', object_type='requisitions.Requisition',
            object_id=str(requisition.pk), action=AuditLog.Action.RETURN,
        )

    def test_return_records_reason_actor_stage_and_notifies_requester_once(self):
        requisition = self.pending()
        response = self.return_request(requisition, reason='  Correct quantities and attach a quotation.  ')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['status'], 'RETURNED_FOR_REVISION')
        self.assertEqual(response.data['return_reason'], 'Correct quantities and attach a quotation.')
        self.assertIsNotNone(response.data['returned_at'])
        self.assertIsNone(response.data['current_level'])
        self.assertIsNone(response.data['submitted_at'])
        self.assertIsNone(response.data['budget_reserved_amount'])
        self.assertFalse(response.data['can_review'])
        audit = self.return_audits(requisition).get()
        self.assertEqual(audit.actor_id, self.holder.pk)
        self.assertEqual(audit.changes['current_level'], {'from': self.budget_level.pk, 'to': None})
        self.assertEqual(audit.changes['status'], {'from': 'SUBMITTED', 'to': 'RETURNED_FOR_REVISION'})
        self.assertIn('Correct quantities and attach a quotation.', audit.details)
        notification = Notification.objects.get(recipient=self.user, title='Requisition returned for revision')
        self.assertIn('Correct quantities and attach a quotation.', notification.message)
        self.assertFalse(Notification.objects.filter(recipient=self.finance_user, event=NotificationEvent.APPROVAL_REQUEST).exists())

    def test_invalid_reasons_have_no_workflow_or_side_effects(self):
        requisition = self.pending()
        notifications = Notification.objects.count()
        audits = AuditLog.objects.count()
        for payload in ({}, {'reason': ''}, {'reason': ' \n\t '}, {'reason': None}, {'reason': []}):
            with self.subTest(payload=payload):
                self.assertEqual(self.return_request(requisition, **payload).status_code, 400)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, 'SUBMITTED')
        self.assertEqual(requisition.current_level_id, self.budget_level.pk)
        self.assertEqual(Notification.objects.count(), notifications)
        self.assertEqual(AuditLog.objects.count(), audits)

    def test_incomplete_item_costs_can_be_returned(self):
        requisition = self.pending()
        requisition.items.update(estimated_unit_cost=None)
        response = self.return_request(requisition, reason='Provide a cost for each item.')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data['payment_totals']['approved_amount'])

    def test_missing_items_can_be_returned(self):
        requisition = self.pending()
        requisition.items.all().delete()
        self.assertEqual(self.return_request(requisition, reason='Add the missing items.').status_code, 200)

    def test_return_does_not_require_available_or_open_budget(self):
        requisition = self.pending()
        self.allocation.amount = Decimal('0.00')
        self.allocation.save()
        self.year.is_closed = True
        self.year.save()
        self.assertEqual(self.return_request(requisition, reason='Correct the funding allocation.').status_code, 200)

    def test_return_releases_existing_reservation(self):
        from .budget import department_budget
        requisition = self.pending()
        requisition.budget_reserved_amount = Decimal('20.00')
        requisition.save()
        self.assertEqual(department_budget(self.department, self.year)['available'], Decimal('80.00'))
        self.assertEqual(self.return_request(requisition, reason='Revise the reserved amount.').status_code, 200)
        self.assertEqual(department_budget(self.department, self.year)['available'], Decimal('100.00'))
        self.assertEqual(self.return_audits(requisition).get().changes['budget_reserved_amount'], {'from': '20.00', 'to': None})

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_role_without_department_assignment_cannot_return(self):
        requisition = self.pending()
        self.other_user.groups.add(self.holder.groups.get())
        response = self.decide(requisition, self.other_user, action='return', reason='Change costs.')
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.return_audits(requisition).exists())

    def test_cost_centre_owner_without_budget_holder_role_cannot_return(self):
        requisition = self.pending()
        self.holder.groups.clear()
        self.assertEqual(self.return_request(requisition, reason='Change costs.').status_code, 403)

    def test_inactive_assignment_or_stage_cannot_return(self):
        requisition = self.pending()
        for obj in (self.center, self.department, self.budget_level, self.holder):
            with self.subTest(model=type(obj).__name__):
                obj.is_active = False
                obj.save()
                # Without the cost centre or department the request is outside the holder's scope.
                expected = 404 if isinstance(obj, (CostCenter, Department)) else 403
                self.assertEqual(self.return_request(requisition, reason='Change costs.').status_code, expected)
                obj.is_active = True
                obj.save()
        self.assertFalse(self.return_audits(requisition).exists())

    def test_budget_holder_cannot_return_own_request(self):
        requisition = self.pending(user=self.holder)
        self.assertEqual(self.return_request(requisition, reason='Change my costs.').status_code, 403)

    def test_budget_holder_cannot_return_after_their_stage(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(self.return_request(requisition, reason='Changed my mind.').status_code, 403)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)
        self.assertEqual(requisition.budget_reserved_amount, Decimal('20.00'))

    def test_anonymous_caller_cannot_return(self):
        requisition = self.pending()
        self.client.force_authenticate(None)
        response = self.client.post(f'{BASE}{requisition.pk}/return/', {'reason': 'Change costs.'}, format='json')
        self.assertIn(response.status_code, (401, 403))

    def test_failed_notification_or_audit_rolls_back_the_entire_return(self):
        for target in ('requisitions.services.notify_user', 'requisitions.views.record_audit'):
            with self.subTest(target=target):
                requisition = self.pending()
                requisition.budget_reserved_amount = Decimal('20.00')
                requisition.save()
                notifications = Notification.objects.count()
                audits = AuditLog.objects.count()
                with patch(target, side_effect=RuntimeError('Persistence unavailable')):
                    with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                        self.return_request(requisition, reason='Correct the cost.')
                requisition.refresh_from_db()
                self.assertEqual(requisition.status, 'SUBMITTED')
                self.assertEqual(requisition.current_level_id, self.budget_level.pk)
                self.assertEqual(requisition.budget_reserved_amount, Decimal('20.00'))
                self.assertEqual(requisition.return_reason, '')
                self.assertIsNone(requisition.returned_at)
                self.assertEqual(Notification.objects.count(), notifications)
                self.assertEqual(AuditLog.objects.count(), audits)

    def test_requester_corrects_and_resubmits_with_return_history_preserved(self):
        requisition = self.pending()
        self.assertEqual(self.return_request(requisition, reason='Correct the requested quantity.').status_code, 200)
        # Returned requests are private to the requester until resubmission.
        self.assertEqual(self.return_request(requisition, reason='Duplicate click.').status_code, 404)
        self.assertEqual(self.client.get(f'{BASE}{requisition.pk}/').status_code, 404)
        self.client.force_authenticate(self.user)
        updated = self.client.patch(f'{BASE}{requisition.pk}/', {'items': [
            {'catalogue_item': self.goods_item.pk, 'quantity': 3, 'estimated_unit_cost': '10.00'},
        ]}, format='json')
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(self.client.post(f'{BASE}{requisition.pk}/submit/', format='json').status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level_id, self.budget_level.pk)
        self.assertEqual(requisition.return_reason, '')
        self.assertIsNone(requisition.returned_at)
        history = self.client.get(f'{BASE}{requisition.pk}/approval-history/')
        self.assertEqual(history.status_code, 200, history.data)
        returns = [row for row in history.data['history'] if row['action'] == AuditLog.Action.RETURN]
        self.assertEqual(len(returns), 1)
        self.assertEqual(returns[0]['approver_id'], self.holder.pk)
        self.assertEqual(returns[0]['stage_id'], self.budget_level.pk)
        self.assertIn('Correct the requested quantity.', returns[0]['details'])
        # Correction does not skip the budget check or use an earlier reservation.
        self.allocation.amount = Decimal('29.99')
        self.allocation.save()
        self.assertEqual(self.decide(requisition).status_code, 400)
        self.assertEqual(self.return_audits(requisition).count(), 1)

    def test_completed_or_rejected_requests_cannot_be_returned(self):
        requisition = self.pending()
        notifications = Notification.objects.count()
        audits = AuditLog.objects.count()
        for request_status in ('APPROVED', 'REJECTED', 'RECEIVED', 'DELIVERED', 'VERIFIED', 'DISPUTED'):
            with self.subTest(status=request_status):
                requisition.status = request_status
                requisition.save()
                self.assertEqual(self.return_request(requisition, reason='Too late.').status_code, 400)
                requisition.refresh_from_db()
                self.assertEqual(requisition.status, request_status)
        self.assertEqual(Notification.objects.count(), notifications)
        self.assertEqual(AuditLog.objects.count(), audits)


@unittest.skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL decision row locks')
class ConcurrentBudgetReturnTests(BudgetHolderApprovalSetup, APITransactionTestCase):
    def decisions_together(self, requisition, actions):
        barrier = Barrier(len(actions))

        def decide(action):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=self.holder.pk))
                barrier.wait(timeout=30)
                return client.post(
                    f'{BASE}{requisition.pk}/{action}/',
                    {'reason': 'Correct the quoted cost.'} if action == 'return' else {},
                    format='json',
                ).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(actions)) as executor:
            return list(executor.map(decide, actions))

    def test_simultaneous_returns_create_one_audit_and_one_notification(self):
        requisition = self.pending()
        self.assertEqual(sorted(self.decisions_together(requisition, ['return', 'return'])), [200, 404])
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, 'RETURNED_FOR_REVISION')
        self.assertIsNone(requisition.current_level)
        self.assertIsNone(requisition.budget_reserved_amount)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.RETURN).count(), 1)
        self.assertEqual(Notification.objects.filter(title='Requisition returned for revision').count(), 1)

    def test_simultaneous_return_and_approval_cannot_both_succeed(self):
        requisition = self.pending()
        returned, approved = self.decisions_together(requisition, ['return', 'approve'])
        requisition.refresh_from_db()
        if returned == 200:
            self.assertEqual(approved, 404)
            self.assertEqual(requisition.status, 'RETURNED_FOR_REVISION')
            self.assertIsNone(requisition.current_level)
            self.assertIsNone(requisition.budget_reserved_amount)
            self.assertFalse(RequisitionReview.objects.filter(requisition=requisition).exists())
        else:
            self.assertEqual(approved, 200)
            self.assertEqual(returned, 403)
            self.assertEqual(requisition.status, 'SUBMITTED')
            self.assertEqual(requisition.current_level_id, self.finance_level.pk)
            self.assertEqual(requisition.budget_reserved_amount, Decimal('20.00'))
            self.assertEqual(RequisitionReview.objects.filter(requisition=requisition).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action__in=[AuditLog.Action.RETURN, AuditLog.Action.APPROVE]).count(), 1)
        self.assertEqual(Notification.objects.filter(title='Requisition returned for revision').count(), int(returned == 200))


class ExceptionApprovalSetup(BudgetHolderApprovalSetup):
    def setUp(self):
        super().setUp()
        self.exception_route = WorkflowRoute.objects.create(
            name='Controlled exception', code='EXCEPTION', requisition_type='goods', is_exception_path=True,
        )
        WorkflowRouteStage.objects.create(route=self.exception_route, name='Exception budget review', order=1, approval_level=self.budget_level)
        WorkflowRouteStage.objects.create(route=self.exception_route, name='Exception finance review', order=2, approval_level=self.finance_level)

    def authorize(self, requisition, user=None, **overrides):
        self.client.force_authenticate(user or self.finance_user)
        data = {'workflow_route': self.exception_route.pk, 'reason': 'Approved alternative sourcing route.'}
        data.update(overrides)
        return self.client.post(f'{BASE}{requisition.pk}/authorize-exception/', data, format='json')

    def exception_audits(self, requisition):
        return AuditLog.objects.filter(
            module='requisitions', object_id=str(requisition.pk),
            action=AuditLog.Action.OTHER, details__startswith='Exception route authorized.',
        )


class ExceptionApprovalTests(ExceptionApprovalSetup, APITestCase):
    def test_independent_authorization_routes_to_assigned_holder_without_approving(self):
        requisition = self.pending()
        count = Notification.objects.filter(recipient=self.holder, event=NotificationEvent.APPROVAL_REQUEST).count()
        response = self.authorize(requisition, reason='  Approved alternative sourcing route.  ')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['status'], 'SUBMITTED')
        self.assertEqual(response.data['workflow_route'], self.exception_route.pk)
        self.assertTrue(response.data['workflow_route_is_exception'])
        self.assertTrue(response.data['exception_authorization_valid'])
        self.assertEqual(response.data['exception_reason'], 'Approved alternative sourcing route.')
        self.assertEqual(response.data['exception_authorized_by'], self.finance_user.pk)
        self.assertEqual(response.data['exception_authorized_amount'], '20.00')
        self.assertIsNone(response.data['budget_reserved_amount'])
        self.assertFalse(RequisitionReview.objects.exists())
        self.assertEqual(Notification.objects.filter(recipient=self.holder, event=NotificationEvent.APPROVAL_REQUEST).count(), count + 1)
        self.assertTrue(Notification.objects.filter(recipient=self.user, title='Exception route authorized').exists())
        audit = self.exception_audits(requisition).get()
        self.assertEqual(audit.actor_id, self.finance_user.pk)
        self.assertEqual(audit.changes['workflow_route'], {'from': self.route.pk, 'to': self.exception_route.pk})

    def test_existing_review_and_approval_apis_enforce_all_exception_stages(self):
        requisition = self.pending()
        self.assertEqual(self.authorize(requisition).status_code, 200)
        self.client.force_authenticate(self.holder)
        listing = self.client.get(REVIEW_BASE)
        self.assertEqual(listing.data['count'], 1)
        self.assertTrue(listing.data['results'][0]['workflow_route_is_exception'])
        detail = self.client.get(f'{REVIEW_BASE}{requisition.pk}/')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertTrue(detail.data['can_review'])
        self.assertTrue(detail.data['can_approve'])
        self.assertEqual(detail.data['exception_authorized_by'], self.finance_user.pk)
        ApprovalRule.objects.create(name='Large legacy band', level=self.budget_level, max_amount='10000')
        self.assertEqual(self.decide(requisition).status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, 'SUBMITTED')
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)
        self.assertEqual(requisition.budget_reserved_amount, Decimal('20.00'))
        self.assertTrue(Notification.objects.filter(recipient=self.finance_user, event=NotificationEvent.APPROVAL_REQUEST).exists())
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, 'APPROVED')
        self.assertEqual(RequisitionReview.objects.count(), 2)

    def test_authorization_does_not_override_budget_or_stage_amount_limit(self):
        requisition = self.pending()
        self.assertEqual(self.authorize(requisition).status_code, 200)
        self.allocation.amount = Decimal('19.99')
        self.allocation.save()
        self.assertEqual(self.decide(requisition).status_code, 400)
        self.allocation.amount = Decimal('100.00')
        self.allocation.save()
        self.budget_level.approval_limit = Decimal('19.99')
        self.budget_level.save()
        # Changing authority configuration invalidates the old grant.
        self.assertEqual(self.authorize(requisition).status_code, 200)
        self.assertEqual(self.decide(requisition).status_code, 403)
        self.assertFalse(RequisitionReview.objects.exists())

    def test_exception_authorization_is_read_only_in_request_payloads(self):
        from .serializers import RequisitionSerializer
        requisition = self.make_requisition()
        fields = {'workflow_route': self.exception_route.pk, 'exception_reason': 'Forged',
                  'exception_authorized_by': self.user.pk, 'exception_authorized_amount': '100000',
                  'exception_authorized_at': str(timezone.now()), 'exception_fingerprint': 'x' * 64}
        serializer = RequisitionSerializer(requisition, data=fields, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        for field in fields:
            self.assertNotIn(field, serializer.validated_data)

    def test_an_exception_route_without_authorization_cannot_be_approved(self):
        requisition = self.pending()
        requisition.workflow_route = self.exception_route
        requisition.save()
        response = self.decide(requisition)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(RequisitionReview.objects.exists())

    def test_changed_request_contents_invalidate_authorization(self):
        requisition = self.pending()
        self.authorize(requisition)
        requisition.items.update(quantity=3)
        self.assertEqual(self.decide(requisition).status_code, 400)
        self.client.force_authenticate(self.holder)
        self.assertFalse(self.client.get(f'{REVIEW_BASE}{requisition.pk}/').data['can_approve'])
        # Independent reauthorization is required before the altered request proceeds.
        self.assertEqual(self.authorize(requisition).status_code, 200)
        self.assertEqual(self.decide(requisition).status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.budget_reserved_amount, Decimal('30.00'))

    def test_changed_route_configuration_invalidates_authorization(self):
        requisition = self.pending()
        self.authorize(requisition)
        stage = self.exception_route.stages.get(order=2)
        stage.is_required = False
        stage.save()
        self.assertEqual(self.decide(requisition).status_code, 400)

    def test_changed_route_type_or_removed_exception_flag_cannot_bypass_authorization(self):
        for changes in ({'requisition_type': 'services'}, {'is_exception_path': False}, {'is_active': False}):
            with self.subTest(changes=changes):
                requisition = self.pending()
                self.assertEqual(self.authorize(requisition).status_code, 200)
                WorkflowRoute.objects.filter(pk=self.exception_route.pk).update(**changes)
                self.assertEqual(self.decide(requisition).status_code, 400)
                WorkflowRoute.objects.filter(pk=self.exception_route.pk).update(requisition_type='goods', is_exception_path=True, is_active=True)

    def test_identical_retry_does_not_repeat_routing_notifications_or_audits(self):
        requisition = self.pending()
        self.authorize(requisition)
        notifications = Notification.objects.count()
        audits = AuditLog.objects.count()
        first_time = Requisition.objects.get(pk=requisition.pk).exception_authorized_at
        self.assertEqual(self.authorize(requisition).status_code, 200)
        self.assertEqual(Notification.objects.count(), notifications)
        self.assertEqual(AuditLog.objects.count(), audits)
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(self.authorize(requisition).status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)
        self.assertEqual(requisition.exception_authorized_at, first_time)
        self.assertEqual(self.exception_audits(requisition).count(), 1)

    def test_route_cannot_be_changed_after_an_approval_in_this_submission(self):
        requisition = self.pending()
        self.assertEqual(self.decide(requisition).status_code, 200)
        self.assertEqual(self.authorize(requisition).status_code, 400)
        requisition.refresh_from_db()
        self.assertEqual(requisition.workflow_route_id, self.route.pk)
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_authorization_requires_active_finance_access(self):
        requisition = self.pending()
        for user in (self.user, self.holder, self.other_user):
            with self.subTest(user=user.pk):
                self.assertEqual(self.authorize(requisition, user).status_code, 403)
        self.finance_user.is_active = False
        self.finance_user.save()
        self.assertEqual(self.authorize(requisition).status_code, 403)
        self.client.force_authenticate(None)
        self.assertIn(self.client.post(f'{BASE}{requisition.pk}/authorize-exception/', {}, format='json').status_code, (401, 403))

    def test_requester_and_assigned_holder_cannot_self_authorize_even_as_staff(self):
        requisition = self.pending()
        for user in (self.user, self.holder):
            user.is_staff = True
            user.save()
            with self.subTest(user=user.pk):
                self.assertEqual(self.authorize(requisition, user).status_code, 403)
        self.assertFalse(self.exception_audits(requisition).exists())

    def test_invalid_reason_or_route_has_no_side_effects(self):
        requisition = self.pending()
        notifications = Notification.objects.count()
        audits = AuditLog.objects.count()
        for fields in ({'reason': ''}, {'reason': ' '}, {'reason': None},
                       {'workflow_route': 0}, {'workflow_route': self.route.pk}):
            with self.subTest(fields=fields):
                self.assertEqual(self.authorize(requisition, **fields).status_code, 400)
        self.assertEqual(self.authorize(requisition, workflow_route=999999).status_code, 404)
        requisition.refresh_from_db()
        self.assertEqual(requisition.workflow_route_id, self.route.pk)
        self.assertIsNone(requisition.exception_authorized_by_id)
        self.assertEqual(Notification.objects.count(), notifications)
        self.assertEqual(AuditLog.objects.count(), audits)

    def test_unassigned_or_inactive_holder_blocks_exception_routing(self):
        requisition = self.pending()
        for obj in (self.center, self.department, self.holder):
            obj.is_active = False
            obj.save()
            with self.subTest(model=type(obj).__name__):
                self.assertEqual(self.authorize(requisition).status_code, 400)
            obj.is_active = True
            obj.save()

    def test_route_must_be_active_matching_sequential_and_start_with_budget_holder(self):
        requisition = self.pending()
        for changes in ({'is_active': False}, {'requisition_type': 'services'}):
            WorkflowRoute.objects.filter(pk=self.exception_route.pk).update(**changes)
            with self.subTest(changes=changes):
                self.assertEqual(self.authorize(requisition).status_code, 400)
            WorkflowRoute.objects.filter(pk=self.exception_route.pk).update(is_active=True, requisition_type='goods')
        stage = self.exception_route.stages.get(order=1)
        stage.is_parallel = True
        stage.save()
        self.assertEqual(self.authorize(requisition).status_code, 400)
        stage.is_parallel = False
        stage.approval_level = ApprovalLevel.objects.create(name='Other reviewer', role='Procurement', order=30)
        stage.save()
        self.assertEqual(self.authorize(requisition).status_code, 400)
        self.exception_route.stages.all().delete()
        self.assertEqual(self.authorize(requisition).status_code, 400)

    def test_authorization_failure_rolls_back_route_metadata_audit_and_notifications(self):
        for target in ('requisitions.services.record_audit', 'requisitions.services.notify_user', 'requisitions.services.alert_approvers'):
            with self.subTest(target=target):
                requisition = self.pending()
                notifications = Notification.objects.count()
                audits = AuditLog.objects.count()
                with patch(target, side_effect=RuntimeError('Persistence failure')):
                    with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                        self.authorize(requisition)
                requisition.refresh_from_db()
                self.assertEqual(requisition.workflow_route_id, self.route.pk)
                self.assertIsNone(requisition.exception_authorized_by_id)
                self.assertEqual(Notification.objects.count(), notifications)
                self.assertEqual(AuditLog.objects.count(), audits)

    def test_return_and_resubmit_clear_authorization_but_preserve_its_audit_history(self):
        requisition = self.pending()
        self.authorize(requisition, reason='Requisition approved for alternative route review.')
        self.assertEqual(self.decide(requisition, action='return', reason='Correct the quantity.').status_code, 200)
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.post(f'{BASE}{requisition.pk}/submit/', format='json').status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.workflow_route_id, self.route.pk)
        self.assertIsNone(requisition.exception_authorized_by_id)
        self.assertIsNone(requisition.exception_authorized_at)
        self.assertIsNone(requisition.exception_authorized_amount)
        self.assertEqual(requisition.exception_reason, '')
        self.assertEqual(requisition.exception_fingerprint, '')
        history = self.client.get(f'{BASE}{requisition.pk}/approval-history/').data['history']
        authorizations = [entry for entry in history if entry['details'].startswith('Exception route authorized.')]
        self.assertEqual(len(authorizations), 1)
        self.assertEqual(authorizations[0]['action'], AuditLog.Action.OTHER)
        self.assertEqual(authorizations[0]['approver_id'], self.finance_user.pk)

    def test_rejection_uses_existing_workflow_and_notifies_requester(self):
        requisition = self.pending()
        self.authorize(requisition)
        self.assertEqual(self.decide(requisition, action='reject', reason='Exception not justified.').status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, 'REJECTED')
        self.assertIsNone(requisition.budget_reserved_amount)
        self.assertTrue(Notification.objects.filter(recipient=self.user, title='Requisition rejected').exists())

    def test_ordinary_and_emergency_submission_never_auto_select_exception_routes(self):
        self.route.is_active = False
        self.route.save()
        ordinary = self.make_requisition()
        self.client.force_authenticate(self.user)
        response = self.client.post(f'{BASE}{ordinary.pk}/submit/', format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('workflow_route', response.data)
        ordinary.refresh_from_db()
        self.assertEqual(ordinary.status, Requisition.Status.DRAFT)
        self.assertIsNone(ordinary.workflow_route_id)
        emergency_route = WorkflowRoute.objects.create(name='Emergency', code='EMERGENCY', is_emergency_path=True)
        WorkflowRouteStage.objects.create(route=emergency_route, name='Emergency budget', order=1, approval_level=self.budget_level)
        emergency = self.make_requisition()
        emergency.is_emergency = True
        emergency.emergency_justification = 'Critical equipment failure.'
        emergency.save()
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.post(f'{BASE}{emergency.pk}/submit/', format='json').status_code, 200)
        emergency.refresh_from_db()
        self.assertEqual(emergency.workflow_route_id, emergency_route.pk)

    def test_database_requires_complete_authorization_metadata(self):
        from django.db import IntegrityError, transaction
        requisition = self.pending()
        for fields in ({'exception_authorized_by': self.finance_user}, {'exception_reason': 'Incomplete'},
                       {'exception_authorized_by': self.finance_user, 'exception_authorized_at': timezone.now(),
                        'exception_reason': 'Incomplete amount', 'exception_fingerprint': 'a' * 64}):
            with self.subTest(fields=fields), self.assertRaises(IntegrityError), transaction.atomic():
                Requisition.objects.filter(pk=requisition.pk).update(**fields)

    def test_route_flags_are_validated_by_api_and_database(self):
        from configuration.serializers import WorkflowRouteSerializer
        from django.db import IntegrityError, transaction
        form = WorkflowRouteSerializer(self.exception_route, data={'is_emergency_path': True}, partial=True)
        self.assertFalse(form.is_valid())
        with self.assertRaises(IntegrityError), transaction.atomic():
            WorkflowRoute.objects.filter(pk=self.exception_route.pk).update(is_emergency_path=True)

    def test_authorizer_cannot_later_approve_their_own_budget_stage_after_role_changes(self):
        requisition = self.pending()
        self.assertEqual(self.authorize(requisition).status_code, 200)
        self.finance_user.groups.add(self.holder.groups.get())
        CostCenter.objects.create(name='Later assignment', code='LATER-EXC', department=self.department, owner=self.finance_user)
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 403)
        self.client.force_authenticate(self.finance_user)
        detail = self.client.get(f'{REVIEW_BASE}{requisition.pk}/').data
        self.assertFalse(detail['can_review'])
        self.assertNotIn(self.finance_user.pk, [approver['id'] for approver in detail['pending_approvers']])
        self.assertFalse(RequisitionReview.objects.exists())
        requisition.title = 'Changed request requiring fresh authorization'
        requisition.save()
        self.assertEqual(self.authorize(requisition).status_code, 403)

    def test_unrepresentable_request_total_is_rejected_before_database_write(self):
        requisition = self.pending()
        requisition.items.update(quantity=100000, estimated_unit_cost=Decimal('999999999999.99'))
        self.assertEqual(self.authorize(requisition).status_code, 400)
        self.assertFalse(self.exception_audits(requisition).exists())

    def test_route_simulation_does_not_treat_exception_as_an_ordinary_route(self):
        from configuration.models import ProcurementRule
        from configuration.services import simulate_route
        ProcurementRule.objects.create(name='Direct sourcing', code='DIRECT-EXC-TEST', procurement_method='direct', min_amount=0)
        self.route.is_active = False
        self.route.save()
        result = simulate_route({'amount': Decimal('20'), 'available': Decimal('100'),
                                 'requester_id': self.user.pk, 'department_id': self.department.pk,
                                 'eligible': True, 'emergency': False, 'requisition_type': 'goods'})
        self.assertTrue(result['blocked'])
        self.assertIn('No matching active approval route', result['reason'])

    def test_configuration_workspace_preserves_exception_route_classification(self):
        from configuration.services import workspace_data, prepare_workspace_change
        from configuration.serializers import WorkflowRouteSerializer
        records = workspace_data(user=self.finance_user)['records']['Approval matrix']
        row = next(record for record in records if record['id'] == f'route:{self.exception_route.pk}')
        self.assertTrue(row['details']['is_exception_path'])
        baseline = prepare_workspace_change('Approval matrix', row)
        self.assertTrue(baseline['is_exception_path'])
        self.assertTrue(WorkflowRouteSerializer(self.exception_route).data['is_exception_path'])
        
    def test_exception_decision_justification_is_in_the_audit_trail(self):
        requisition = self.pending()
        self.assertEqual(self.authorize(requisition).status_code, 200)
        response = self.decide(requisition, comment="Sole supplier available.")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(RequisitionReview.objects.get().comment, "Sole supplier available.")
        self.assertTrue(AuditLog.objects.filter(
            action=AuditLog.Action.APPROVE, details__icontains="Sole supplier available.",
        ).exists())


@unittest.skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL exception authorization row locks')
class ConcurrentExceptionApprovalTests(ExceptionApprovalSetup, APITransactionTestCase):
    def decisions_together(self, requisition, actions):
        barrier = Barrier(len(actions))

        def decide(action):
            close_old_connections()
            try:
                client = APIClient()
                actor = self.finance_user if action == 'authorize-exception' else self.holder
                client.force_authenticate(User.objects.get(pk=actor.pk))
                payload = {'workflow_route': self.exception_route.pk, 'reason': 'Independent exception authorization.'} if action == 'authorize-exception' else {}
                barrier.wait(timeout=30)
                return client.post(f'{BASE}{requisition.pk}/{action}/', payload, format='json').status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(actions)) as executor:
            return list(executor.map(decide, actions))

    def test_simultaneous_identical_authorizations_do_not_repeat_side_effects(self):
        requisition = self.pending()
        notifications = Notification.objects.count()
        self.assertEqual(self.decisions_together(requisition, ['authorize-exception', 'authorize-exception']), [200, 200])
        self.assertEqual(self.exception_audits(requisition).count(), 1)
        self.assertEqual(Notification.objects.count(), notifications + 2)
        requisition.refresh_from_db()
        self.assertEqual(requisition.workflow_route_id, self.exception_route.pk)
        self.assertEqual(requisition.current_level_id, self.budget_level.pk)
        self.assertFalse(RequisitionReview.objects.exists())

    def test_rerouting_cannot_overwrite_a_concurrent_approval(self):
        requisition = self.pending()
        authorized, approved = self.decisions_together(requisition, ['authorize-exception', 'approve'])
        self.assertEqual(approved, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, 'SUBMITTED')
        self.assertEqual(requisition.current_level_id, self.finance_level.pk)
        self.assertEqual(requisition.budget_reserved_amount, Decimal('20.00'))
        self.assertEqual(RequisitionReview.objects.count(), 1)
        if authorized == 200:
            self.assertEqual(requisition.workflow_route_id, self.exception_route.pk)
            self.assertEqual(self.exception_audits(requisition).count(), 1)
        else:
            self.assertEqual(authorized, 400)
            self.assertEqual(requisition.workflow_route_id, self.route.pk)
            self.assertFalse(self.exception_audits(requisition).exists())

class ReviewDetailActionsTests(RequisitionTestBase):
    """BH-003: the review detail names the requester and lists the allowed actions."""

    def setUp(self):
        super().setUp()
        ApprovalLevel.objects.all().delete()
        self.level = ApprovalLevel.objects.create(
            name="Department Head", order=1, role="Approver"
        )

    def submitted_for_head(self, **overrides):
        requisition = self.make_requisition()
        requisition.status = Requisition.Status.SUBMITTED
        requisition.submitted_at = timezone.now()
        requisition.current_level = self.level
        for field, value in overrides.items():
            setattr(requisition, field, value)
        requisition.save()
        return requisition

    def test_review_detail_shows_the_requester_name_and_total(self):
        requisition = self.submitted_for_head()
        self.client.force_authenticate(self.head)
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["requester_name"], self.user.get_username())
        self.assertEqual(
            Decimal(str(response.data["estimated_total"])), Decimal("20.00")
        )

    def test_review_detail_lists_the_actions_the_head_may_take(self):
        requisition = self.submitted_for_head()
        self.client.force_authenticate(self.head)
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertIsInstance(response.data["available_actions"], list)
        self.assertTrue(response.data["can_return"])
        self.assertIn("return", response.data["available_actions"])
        if response.data["can_approve"]:
            self.assertIn("approve", response.data["available_actions"])
        if response.data["can_reject"]:
            self.assertIn("reject", response.data["available_actions"])

    def test_available_actions_match_what_the_endpoints_allow(self):
        requisition = self.submitted_for_head()
        self.client.force_authenticate(self.head)
        actions = self.client.get(f"{REVIEW_BASE}{requisition.id}/").data[
            "available_actions"
        ]
        reject = self.client.post(
            f"{BASE}{requisition.id}/reject/", {"reason": "Check."}, format="json"
        )
        # The reject endpoint answers 200 exactly when "reject" is offered.
        self.assertEqual("reject" in actions, reject.status_code == 200, reject.data)

    def test_no_actions_are_offered_once_the_request_is_no_longer_submitted(self):
        requisition = self.submitted_for_head(status=Requisition.Status.APPROVED)
        self.client.force_authenticate(self.head)
        response = self.client.get(f"{REVIEW_BASE}{requisition.id}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["available_actions"], [])
        self.assertFalse(response.data["can_reject"])
        self.assertFalse(response.data["can_return"])


class ProcurementBidEvaluationTests(RequisitionTestBase, APITestCase):
    """PROC-05: bid evaluations and conflict-of-interest declarations."""

    BASE_EVAL = "/api/procurement/bid-evaluations/"
    BASE_COI = "/api/procurement/coi-declarations/"

    def setUp(self):
        super().setUp()
        self.procurement_user = make_user("procurement-officer")
        self.procurement_user.groups.add(Group.objects.create(name="Procurement Officer"))
        self.other_user = make_user("someone-else")
        self.requisition = self.make_requisition()

    def test_procurement_officer_can_create_bid_evaluation(self):
        self.client.force_authenticate(self.procurement_user)
        response = self.client.post(
            self.BASE_EVAL,
            {
                "requisition": self.requisition.pk,
                "criteria": "Price, technical, delivery.",
                "score": "85.50",
                "recommendation": "award",
                "notes": "Looks good.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["score"], "85.50")
        self.assertEqual(response.data["recommendation"], "award")
        self.assertEqual(response.data["evaluator_name"], self.procurement_user.get_full_name())

    def test_non_procurement_user_cannot_create_bid_evaluation(self):
        self.client.force_authenticate(self.head)
        response = self.client.post(
            self.BASE_EVAL,
            {
                "requisition": self.requisition.pk,
                "criteria": "Price.",
                "score": "90.00",
                "recommendation": "award",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_bid_evaluation_score_must_be_in_range(self):
        self.client.force_authenticate(self.procurement_user)
        response = self.client.post(
            self.BASE_EVAL,
            {
                "requisition": self.requisition.pk,
                "criteria": "Price.",
                "score": "101.00",
                "recommendation": "award",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_list_bid_evaluations(self):
        self.client.force_authenticate(self.procurement_user)
        self.client.post(
            self.BASE_EVAL,
            {
                "requisition": self.requisition.pk,
                "criteria": "Price.",
                "score": "80.00",
                "recommendation": "award",
            },
            format="json",
        )
        response = self.client.get(self.BASE_EVAL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)

    def test_retrieve_bid_evaluation(self):
        self.client.force_authenticate(self.procurement_user)
        create = self.client.post(
            self.BASE_EVAL,
            {
                "requisition": self.requisition.pk,
                "criteria": "Price.",
                "score": "75.00",
                "recommendation": "rebid",
            },
            format="json",
        )
        eval_pk = create.data["id"]
        response = self.client.get(f"{self.BASE_EVAL}{eval_pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["score"], "75.00")
        self.assertEqual(response.data["recommendation"], "rebid")

    def test_procurement_officer_can_create_coi_declaration(self):
        self.client.force_authenticate(self.procurement_user)
        response = self.client.post(
            self.BASE_COI,
            {
                "requisition": self.requisition.pk,
                "status": "none",
                "details": "No conflict.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], "none")
        self.assertEqual(response.data["declarer_name"], self.procurement_user.get_full_name())

    def test_coi_declaration_is_unique_per_requisition_per_user(self):
        self.client.force_authenticate(self.procurement_user)
        self.client.post(
            self.BASE_COI,
            {
                "requisition": self.requisition.pk,
                "status": "none",
                "details": "No conflict.",
            },
            format="json",
        )
        response = self.client.post(
            self.BASE_COI,
            {
                "requisition": self.requisition.pk,
                "status": "declared",
                "details": "Changed mind.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)


class ProcurementExternalApprovalLinkTests(RequisitionTestBase, APITestCase):
    """PROC-06: external secure approval links for external approvers."""

    BASE_LINKS = "/api/procurement/external-approvals/"

    def setUp(self):
        super().setUp()
        self.procurement_user = make_user("procurement-officer")
        self.procurement_user.groups.add(Group.objects.create(name="Procurement Officer"))
        self.other_user = make_user("someone-else")
        self.requisition = self.make_requisition()
        from django.utils import timezone
        from datetime import timedelta
        self.future = timezone.now() + timedelta(days=7)

    def test_procurement_officer_can_create_external_approval_link(self):
        self.client.force_authenticate(self.procurement_user)
        response = self.client.post(
            self.BASE_LINKS,
            {
                "requisition": self.requisition.pk,
                "approver_email": "external@example.com",
                "approver_name": "External Approver",
                "expires_at": self.future.isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["approver_email"], "external@example.com")
        self.assertIsNotNone(response.data["token"])
        self.assertEqual(response.data["creator_name"], self.procurement_user.get_full_name())
        self.assertFalse(response.data["is_used"])
        self.assertFalse(response.data["is_expired"])

    def test_non_procurement_user_cannot_create_external_approval_link(self):
        self.client.force_authenticate(self.head)
        response = self.client.post(
            self.BASE_LINKS,
            {
                "requisition": self.requisition.pk,
                "approver_email": "external@example.com",
                "expires_at": self.future.isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_expires_at_must_be_in_future(self):
        self.client.force_authenticate(self.procurement_user)
        past = "2020-01-01T00:00:00Z"
        response = self.client.post(
            self.BASE_LINKS,
            {
                "requisition": self.requisition.pk,
                "approver_email": "external@example.com",
                "expires_at": past,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_list_external_approval_links(self):
        self.client.force_authenticate(self.procurement_user)
        self.client.post(
            self.BASE_LINKS,
            {
                "requisition": self.requisition.pk,
                "approver_email": "external@example.com",
                "expires_at": self.future.isoformat(),
            },
            format="json",
        )
        response = self.client.get(self.BASE_LINKS)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)

    def test_retrieve_external_approval_link(self):
        self.client.force_authenticate(self.procurement_user)
        create = self.client.post(
            self.BASE_LINKS,
            {
                "requisition": self.requisition.pk,
                "approver_email": "external@example.com",
                "expires_at": self.future.isoformat(),
            },
            format="json",
        )
        link_pk = create.data["id"]
        response = self.client.get(f"{self.BASE_LINKS}{link_pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], link_pk)
        self.assertEqual(response.data["approver_email"], "external@example.com")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class CombinedSourcingTests(SolicitationSetup, RequisitionTestBase):
    def setUp(self):
        super().setUp()
        from configuration.models import ProcurementRule
        self.second = self.make_requisition()
        self.second.status = Requisition.Status.APPROVED
        self.second.title = "Second approved request"
        self.second.save()
        self.second.items.update(estimated_unit_cost=100)
        self.rule = ProcurementRule.objects.create(name="Combined RFQ", code="COMB-RFQ", procurement_method="rfq", min_amount=0, max_amount=100000000, minimum_quotes=3)

    def combined(self, **extra):
        return self.client.post(self.url, {"requisitions": [self.requisition.pk, self.second.pk], "title": "Combined learning requirements", "kind": "RFQ", "procurement_rule": self.rule.pk, "instructions": "Quote for every lot, identify delivery dates and taxes.", "closing_at": (timezone.now() + timedelta(days=7)).isoformat(), **extra}, format="json")

    def test_line_without_estimate_is_valued_at_its_catalogue_price(self):
        from .sourcing import sourcing_request_total
        self.second.items.update(estimated_unit_cost=None)
        self.goods_item.unit_price = Decimal("4000.00"); self.goods_item.save()
        self.assertEqual(sourcing_request_total([self.requisition, self.second]), Decimal("8200.00"))
        pk = self.combined().data["id"]
        self.assertEqual(self.publish(pk).status_code, 200)

    def test_publish_names_items_without_any_price(self):
        self.second.items.update(estimated_unit_cost=None)
        self.goods_item.unit_price = None; self.goods_item.save()
        pk = self.combined().data["id"]
        response = self.publish(pk)
        self.assertEqual(response.status_code, 400)
        message = str(response.data["procurement_rule"])
        self.assertIn(f"{self.goods_item.name} (Second approved request)", message)
        self.assertNotIn("No active", message)

    def test_publish_states_the_value_no_rule_covers(self):
        pk = self.combined().data["id"]
        self.rule.max_amount = 10; self.rule.save()
        from configuration.models import ProcurementRule
        ProcurementRule.objects.filter(procurement_method="rfq").exclude(pk=self.rule.pk).update(is_active=False)
        response = self.publish(pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn("No active Request for quotation procurement rule covers UGX 400", str(response.data["procurement_rule"]))

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_unconfigured_email_is_not_reported_as_delivered(self):
        from .models import SolicitationInvitation
        pk = self.combined().data["id"]
        self.assertEqual(self.publish(pk).status_code, 200)
        self.assertEqual(SolicitationInvitation.objects.filter(delivery_status="FAILED").count(), 3)
        self.assertTrue(all("not configured" in item.last_error for item in SolicitationInvitation.objects.all()))

    def test_both_lots_expose_authoritative_route_in_request_list(self):
        self.assertEqual(self.combined().status_code, 201)
        response = self.client.get(BASE)
        self.assertEqual(response.status_code, 200)
        records = response.data.get("results", response.data) if isinstance(response.data, dict) else response.data
        lots = [item for item in records if item["id"] in [self.requisition.pk, self.second.pk]]
        self.assertEqual(len(lots), 2)
        self.assertTrue(all(item["procurement_method"] == "rfq" and item["sourcing_status"] == "DRAFT" for item in lots))

    def test_batch_resumes_saved_document_and_supports_rfp(self):
        from .models import Solicitation
        self.rule.procurement_method = "rfp"; self.rule.save()
        created = self.combined(kind="RFP")
        self.assertEqual(created.status_code, 201, created.data)
        payload = {"id": created.data["id"], "requisitions": [self.requisition.pk, self.second.pk], "kind": "RFP", "procurement_rule": self.rule.pk, "instructions": "Updated requirements", "title": "Revised proposal", "closing_at": (timezone.now() + timedelta(days=9)).isoformat()}
        response = self.client.post(f"{self.url}batch/", {"documents": [payload]}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Solicitation.objects.count(), 1)
        self.assertEqual(response.data[0]["document"]["instructions"], "Updated requirements")

    def test_combines_lots_downloads_pdf_word_and_emails_pdf_to_each_supplier(self):
        from io import BytesIO
        from zipfile import ZipFile
        from pypdf import PdfReader
        from django.core import mail
        from .models import SolicitationRequisition
        created = self.combined()
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["requisition_ids"], [self.requisition.pk, self.second.pk])
        self.assertEqual(len(created.data["document"]["lots"]), 2)
        self.assertEqual(SolicitationRequisition.objects.count(), 2)
        pk = created.data["id"]
        pdf = self.client.get(f"{self.url}{pk}/document/?file_format=pdf")
        self.assertEqual(pdf.status_code, 200)
        text = "\n".join(p.extract_text() for p in PdfReader(BytesIO(b"".join(pdf.streaming_content))).pages)
        self.assertIn("PREPARED", text)
        self.assertIn("Second approved request", text)
        self.assertIn("ITEM / SPECIFICATION", text)
        self.assertNotIn("UNIT COST", text)
        self.assertNotIn("TOTAL COST", text)
        self.assertIn("SUBMISSION DEADLINE", text)
        word = self.client.get(f"{self.url}{pk}/document/?file_format=docx")
        self.assertEqual(word.status_code, 200)
        with ZipFile(BytesIO(b"".join(word.streaming_content))) as archive:
            self.assertIn(b"Second approved request", archive.read("word/document.xml"))
        published = self.publish(pk)
        self.assertEqual(published.status_code, 200, published.data)
        self.assertEqual(len(mail.outbox), 3)
        self.assertTrue(all(message.attachments[0][0].endswith(".pdf") for message in mail.outbox))
        self.assertTrue(all("?supplierInvitation=" in message.body for message in mail.outbox))
        sent_pdf = mail.outbox[0].attachments[0][1]
        self.assertIn("SENT", PdfReader(BytesIO(sent_pdf)).pages[0].extract_text())
        pdf = self.client.get(f"{self.url}{pk}/document/?file_format=pdf")
        self.assertEqual(b"".join(pdf.streaming_content), sent_pdf)
        self.assertEqual(self.combined(requisitions=[self.second.pk]).status_code, 400)

    def test_rechecks_requests_and_requires_current_administrator_policy(self):
        created = self.combined()
        pk = created.data["id"]
        self.second.status = Requisition.Status.REJECTED; self.second.save()
        self.assertEqual(self.publish(pk).status_code, 400)
        self.second.status = Requisition.Status.APPROVED; self.second.save()
        from configuration.models import ProcurementRule
        ProcurementRule.objects.filter(procurement_method="rfq").update(is_active=False)
        self.assertEqual(self.publish(pk).status_code, 400)
        from .models import SolicitationInvitation
        self.assertFalse(SolicitationInvitation.objects.exists())

    def test_rejects_unapproved_duplicate_self_processed_and_already_sourced_lots(self):
        for ids in ([self.requisition.pk, self.requisition.pk], [self.requisition.pk, 999999]):
            self.assertEqual(self.combined(requisitions=ids).status_code, 400)
        self.second.status = Requisition.Status.DRAFT; self.second.save()
        self.assertEqual(self.combined().status_code, 400)
        self.second.status = Requisition.Status.APPROVED; self.second.requester = self.officer; self.second.save()
        self.assertEqual(self.combined().status_code, 403)
        self.second.requester = self.user; self.second.save()
        self.assertEqual(self.combined().status_code, 201)
        single = self.client.post(BASE + "single-source/", {"requisition": self.second.pk, "supplier": self.suppliers[0].pk, "justification": "Manufacturer"})
        self.assertEqual(single.status_code, 400)

    def test_published_contents_are_frozen_and_supplier_copy_excludes_estimates(self):
        from .models import Solicitation
        pk = self.combined().data["id"]
        self.assertEqual(self.publish(pk).status_code, 200)
        solicitation = Solicitation.objects.get(pk=pk)
        token = solicitation.invitations.first().token
        self.second.title = "Changed after publication"; self.second.save()
        self.client.force_authenticate(None)
        response = self.client.get(reverse("supplier-solicitation", args=[token]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["lots"][1]["title"], "Second approved request")
        self.assertNotIn("estimated_unit_cost", str(response.data))
        self.assertNotIn("budget", response.data)
        self.assertEqual(self.client.get(reverse("supplier-solicitation-document", args=[token])).status_code, 200)
        self.second.archived_at = timezone.now(); self.second.save()
        self.assertEqual(self.client.get(reverse("supplier-solicitation", args=[token])).status_code, 404)
        self.assertEqual(self.client.get(reverse("supplier-solicitation-document", args=[token])).status_code, 404)

    def test_batch_creation_is_atomic_and_drafts_release_lots_when_discarded(self):
        from .models import Solicitation, SolicitationRequisition
        payload = {"requisitions": [self.requisition.pk], "kind": "RFQ", "procurement_rule": self.rule.pk, "instructions": "Supply materials", "closing_at": (timezone.now() + timedelta(days=7)).isoformat()}
        invalid = {**payload, "requisitions": [self.second.pk], "closing_at": timezone.now().isoformat()}
        response = self.client.post(f"{self.url}batch/", {"documents": [payload, invalid]}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Solicitation.objects.exists())
        self.assertFalse(SolicitationRequisition.objects.exists())
        pk = self.combined().data["id"]
        self.assertEqual(self.client.delete(f"{self.url}{pk}/").status_code, 204)
        self.assertFalse(SolicitationRequisition.objects.exists())
        self.assertEqual(self.combined().status_code, 201)

    def test_batch_publication_rolls_back_all_documents_if_one_request_is_ineligible(self):
        from .models import Solicitation, SolicitationInvitation
        first = self.combined(requisitions=[self.requisition.pk]).data["id"]
        second = self.combined(requisitions=[self.second.pk]).data["id"]
        self.second.archived_at = timezone.now(); self.second.save()
        response = self.client.post(f"{self.url}batch/publish/", {"documents": [first, second], "suppliers": [s.pk for s in self.suppliers]}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Solicitation.objects.filter(status="PUBLISHED").exists())
        self.assertFalse(SolicitationInvitation.objects.exists())

    def test_tender_opening_and_active_sourcing_method_are_enforced(self):
        from .models import Solicitation, SupplierQuote
        self.rule.procurement_method = "restricted_tender"; self.rule.save()
        opening = timezone.now() + timedelta(days=8)
        invalid = self.combined(kind="RESTRICTED_TENDER")
        self.assertEqual(invalid.status_code, 400)
        created = self.combined(kind="RESTRICTED_TENDER", opening_at=opening.isoformat())
        self.assertEqual(created.status_code, 201, created.data)
        pk = created.data["id"]
        self.assertEqual(self.publish(pk).status_code, 200)
        invitation = Solicitation.objects.get(pk=pk).invitations.first()
        self.client.force_authenticate(None)
        response = self.client.post(reverse("supplier-solicitation", args=[invitation.token]), {"amount": "100", "response": "All lots, deliver in 14 days."})
        self.assertEqual(response.status_code, 201)
        self.client.force_authenticate(self.officer)
        self.assertEqual(self.client.get(f"{self.url}{pk}/quotes/").status_code, 403)
        Solicitation.objects.filter(pk=pk).update(closing_at=timezone.now()-timedelta(seconds=1), published_at=timezone.now()-timedelta(days=2))
        self.assertEqual(self.client.get(f"{self.url}{pk}/quotes/").status_code, 403)
        Solicitation.objects.filter(pk=pk).update(opening_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.client.get(f"{self.url}{pk}/quotes/").status_code, 200)
        self.assertEqual(SupplierQuote.objects.count(), 1)

    def test_only_explicitly_selected_lot_attachments_can_be_downloaded(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import RequisitionAttachment, Solicitation
        asset = RequisitionAttachment.objects.create(requisition=self.second, file=SimpleUploadedFile("specification.txt", b"Public specifications"), original_name="specification.txt", uploaded_by=self.user)
        other = RequisitionAttachment.objects.create(requisition=self.second, file=SimpleUploadedFile("internal.txt", b"Internal estimates"), original_name="internal.txt", uploaded_by=self.user)
        self.addCleanup(asset.file.delete, save=False); self.addCleanup(other.file.delete, save=False)
        pk = self.combined(shared_attachment_ids=[asset.pk]).data["id"]
        self.assertEqual(self.publish(pk).status_code, 200)
        token = Solicitation.objects.get(pk=pk).invitations.first().token
        self.client.force_authenticate(None)
        allowed = self.client.get(reverse("supplier-solicitation-attachment", args=[token, asset.pk]))
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(b"".join(allowed.streaming_content), b"Public specifications")
        self.assertEqual(self.client.get(reverse("supplier-solicitation-attachment", args=[token, other.pk])).status_code, 404)
