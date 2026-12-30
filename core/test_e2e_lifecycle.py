"""P8: one purchase request through the whole procurement lifecycle over the HTTP API.

Reuses the requisition test fixtures (``BudgetHolderApprovalSetup``): a
configured goods route with a Department Head, Budget Holder and Finance stage,
a financial year and a cost-centre allocation. Email uses Django's test
(locmem) transport. The only steps not driven through the API are noted inline.
"""

import re
import shutil
import tempfile
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from audit.models import AuditLog
from configuration.models import WorkflowRouteStage
from configuration.services import organisation_today
from core.testing import TemporaryMediaMixin
from deliveries.models import Delivery
from departments.models import Department, DepartmentMembership
from invoices.models import SupplierInvoice
from notifications.models import Notification, NotificationEvent
from requisitions.models import PurchaseOrder, Requisition, RequisitionPayment, Solicitation, SupplierQuoteAttachment
from requisitions.tests import BASE, MY_BASE, BudgetHolderApprovalSetup, RequisitionTestBase, make_user
from stores.models import DiscrepancyPhoto, GoodsReceipt
from suppliers.models import Supplier, SupplierAccount, SupplierDocument

User = get_user_model()
PNG = b"\x89PNG\r\n\x1a\n" + b"p8-photo" * 8
PRIVATE_FIELDS = (
    (SupplierQuoteAttachment, "file"), (SupplierDocument, "file"), (DiscrepancyPhoto, "file"),
    (RequisitionPayment, "evidence"), (SupplierInvoice, "document"),
)


def role(name, group):
    user = make_user(name)
    user.groups.add(Group.objects.get_or_create(name=group)[0])
    return user


@override_settings(SUPPLIER_REGISTRATION_INVITATION_REQUIRED=False)
class P8LifecycleTests(BudgetHolderApprovalSetup, TemporaryMediaMixin, APITestCase):
    payload = RequisitionTestBase.payload

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = tempfile.mkdtemp(prefix="pms-p8-")
        cls.addClassCleanup(shutil.rmtree, folder, True)
        for model, field in PRIVATE_FIELDS:
            storage_patch = patch.object(model._meta.get_field(field), "storage", FileSystemStorage(location=folder))
            storage_patch.start()
            cls.addClassCleanup(storage_patch.stop)

    def setUp(self):
        super().setUp()
        # The configured route: Department Head, then Budget Holder, then Finance.
        head_level = ApprovalLevel.objects.create(name="Head review", role="Department Head", order=0)
        WorkflowRouteStage.objects.create(route=self.route, name="Department head", order=0, approval_level=head_level)
        DepartmentMembership.objects.create(user=self.user, department=self.department, is_active=True)
        self.procurement = role("p8-procurement", "Procurement Officer")
        self.store = role("p8-store", "Store Manager")
        self.invoice_recorder = role("p8-finance-recorder", "Finance")
        self.invoice_reviewer = role("p8-finance-reviewer", "Finance")
        self.outsider_department = Department.objects.create(name="P8 Arts", code="P8A", head=make_user("p8-arts-head"))
        self.outsider = make_user("p8-outsider")
        DepartmentMembership.objects.create(user=self.outsider, department=self.outsider_department, is_active=True)

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def assert_audited(self, instance, **filters):
        self.assertTrue(
            AuditLog.objects.filter(object_id=str(instance.pk), **filters).exists(),
            f"No audit entry for {instance._meta.label} {instance.pk} {filters}",
        )

    # Steps -----------------------------------------------------------------

    def raise_request(self):
        created = self.as_user(self.user).post(MY_BASE, self.payload(title="P8 Lab chairs"), format="json")
        self.assertEqual(created.status_code, 201, created.data)
        request = Requisition.objects.get(pk=created.data["id"])
        submitted = self.client.post(f"{MY_BASE}{request.pk}/submit/")
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(submitted.data["status"], "SUBMITTED")
        self.assert_audited(request, action=AuditLog.Action.CREATE)
        return request

    def approve_through_route(self, request):
        for approver in (self.head, self.holder, self.finance_user):
            response = self.decide(request, approver)
            self.assertEqual(response.status_code, 200, (approver.username, response.data))
            self.assert_audited(request, actor=approver)
        request.refresh_from_db()
        self.assertEqual(request.status, Requisition.Status.APPROVED)
        self.assertTrue(Notification.objects.filter(recipient=self.user).exists())

    def register_supplier(self):
        payload = {
            "name": "P8 Office Goods Ltd", "registration_number": "P8-REG-1", "contact_person": "Rita Kamya",
            "email": "p8-supplier@example.test", "phone": "+256 700 123456",
            "password": "P8-North-Ridge!Secure-Password", "password_confirm": "P8-North-Ridge!Secure-Password",
        }
        self.client.force_authenticate(None)
        # Three lifecycle tests share this helper. Each scenario gets its own
        # cache, while both requests in it share the normal registration quota.
        self.enterContext(self.settings(CACHES={"default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": self.id(),
        }}))
        with patch("suppliers.services.send_mail") as sent:
            self.assertEqual(self.client.post(reverse("supplier-register-request-code"),
                                              {"email": payload["email"]}, format="json").status_code, 200)
        code = re.search(r"\b(\d{6})\b", sent.call_args.kwargs["message"]).group(1)
        verified = self.client.post(reverse("supplier-register-verify"), {**payload, "code": code}, format="json")
        self.assertEqual(verified.status_code, 201, verified.data)
        supplier = Supplier.objects.get(email=payload["email"])
        self.assertEqual(supplier.status, Supplier.Status.PENDING)
        approved = self.as_user(self.procurement).post(reverse("supplier-approve", args=[supplier.pk]), {}, format="json")
        self.assertEqual(approved.status_code, 200, approved.data)
        supplier.refresh_from_db()
        self.assertEqual(supplier.status, Supplier.Status.ACTIVE)
        self.assert_audited(supplier)
        supplier_user = SupplierAccount.objects.get(supplier=supplier).user
        document = self.as_user(supplier_user).post(reverse("supplier-document-list"), {
            "document_type": "TAX_CLEARANCE",
            "file": SimpleUploadedFile("tax.pdf", b"%PDF-1.4\n%p8", content_type="application/pdf"),
            "expiry_date": (organisation_today() + timedelta(days=90)).isoformat(),
        }, format="multipart")
        self.assertEqual(document.status_code, 201, document.data)
        return supplier, supplier_user

    def source(self, request, supplier):
        from configuration.models import ProcurementRule

        ProcurementRule.objects.create(
            name="Lifecycle RFQ", code="P8-RFQ", procurement_method="rfq", minimum_quotes=3,
        )
        client = self.as_user(self.procurement)
        draft = client.post(f"{BASE}solicitations/", {
            "requisition": request.pk, "kind": "RFQ", "instructions": "Quote for the listed chairs.",
            "closing_at": (timezone.now() + timedelta(days=7)).isoformat(),
        }, format="json")
        self.assertEqual(draft.status_code, 201, draft.data)
        solicitation = Solicitation.objects.get(pk=draft.data["id"])
        # The configured minimum is three invited suppliers; the other two do not quote.
        others = [Supplier.objects.create(name=f"P8 Bidder {index}", email=f"p8-bidder{index}@example.test",
                                          status=Supplier.Status.ACTIVE) for index in (1, 2)]
        with self.captureOnCommitCallbacks(execute=True):
            published = client.post(f"{BASE}solicitations/{solicitation.pk}/publish/",
                                    {"suppliers": [supplier.pk] + [other.pk for other in others]}, format="json")
        self.assertEqual(published.status_code, 200, published.data)
        self.assertTrue(any(supplier.email in message.to for message in mail.outbox))
        self.assert_audited(solicitation)
        return solicitation

    def quote(self, supplier_user):
        client = self.as_user(supplier_user)
        invitations = client.get(reverse("supplier-rfq-list")).data
        self.assertEqual(len(invitations), 1)
        invitation_id = invitations[0]["invitation_id"]
        detail = client.get(reverse("supplier-rfq-detail", args=[invitation_id])).data
        # Quote line keys are free text; one per RFQ item.
        lines = [{"line_key": f"item-{index}", "quantity": item["quantity"], "unit_price": "9.00"}
                 for index, item in enumerate(detail["items"], start=1)]
        submitted = client.post(reverse("supplier-rfq-quote", args=[invitation_id]), {
            "amount": str(sum(9 * item["quantity"] for item in detail["items"])) + ".00",
            "response": "We can supply the chairs.", "valid_until": (organisation_today() + timedelta(days=30)).isoformat(),
            "delivery_days": 7, "delivery_terms": "Door to door", "payment_terms": "30 days", "lines": lines,
        }, format="json")
        self.assertEqual(submitted.status_code, 201, submitted.data)
        attached = client.post(reverse("supplier-rfq-quote-attachments", args=[invitation_id]), {
            "file": SimpleUploadedFile("offer.pdf", b"%PDF-1.4 p8 offer", content_type="application/pdf"),
        }, format="multipart")
        self.assertEqual(attached.status_code, 201, attached.data)
        self.assertTrue(Notification.objects.filter(recipient=self.procurement).exists())
        return submitted.data["id"]

    def award_and_order(self, request, solicitation, quote_id, supplier):
        client = self.as_user(self.procurement)
        quotes = client.get(reverse("solicitation-quotes", args=[solicitation.pk])).data
        quotes = quotes["results"] if isinstance(quotes, dict) else quotes
        self.assertEqual([row["id"] for row in quotes], [quote_id])
        attachment = quotes[0]["attachments"][0]
        download = client.get(attachment["download_url"])
        self.assertEqual(b"".join(download.streaming_content), b"%PDF-1.4 p8 offer")
        declaration = client.post("/api/procurement/coi-declarations/", {
            "requisition": request.pk, "status": "none",
        }, format="json")
        self.assertEqual(declaration.status_code, 201, declaration.data)
        evaluation = client.post("/api/procurement/bid-evaluations/", {
            "requisition": request.pk, "criteria": "Price and delivery", "score": "90.00",
            "recommendation": "award", "notes": "Lowest compliant offer.",
        }, format="json")
        self.assertEqual(evaluation.status_code, 201, evaluation.data)
        cfo = role("p8-cfo", "CFO")
        client = self.as_user(cfo)
        award = client.post(reverse("solicitation-award-list", args=[solicitation.pk]),
                            {"winning_quote": quote_id, "justification": "Lowest compliant offer"}, format="json")
        self.assertEqual(award.status_code, 201, award.data)
        finalized = client.post(reverse("solicitation-award-finalize", args=[solicitation.pk, award.data["id"]]), {}, format="json")
        self.assertEqual(finalized.status_code, 200, finalized.data)
        client = self.as_user(self.procurement)
        generated = client.post(reverse("requisition-purchase-order-generate", args=[request.pk]), {
            "supplier": supplier.pk, "quote": quote_id, "delivery_address": "Main store", "terms": "Deliver within 7 days",
            "expected_delivery_date": (organisation_today() + timedelta(days=7)).isoformat(),
            # Order prices follow the awarded quote.
            "line_prices": [{"requisition_item": item.pk, "unit_price": "9.00"} for item in request.items.all()],
        }, format="json")
        self.assertEqual(generated.status_code, 201, generated.data)
        order = PurchaseOrder.objects.get(requisition=request)
        # Award-backed orders require a real CFO signature before dispatch.
        for user, address in ((self.store, "p8-store@example.test"), (self.invoice_recorder, "p8-finance@example.test")):
            user.email = address
            user.save(update_fields=["email"])
        cfo.email = "p8-cfo@example.test"
        cfo.save(update_fields=["email"])
        requested = self.as_user(self.procurement).post(
            reverse("purchase-order-signing", args=[order.pk]), {"action": "request_cfo"}, format="json",
        )
        self.assertEqual(requested.status_code, 200, requested.data)
        image = BytesIO()
        Image.new("RGB", (80, 30), "white").save(image, format="PNG")
        signature = self.as_user(cfo).put(
            reverse("purchase-order-signature"),
            {"signature": SimpleUploadedFile("p8-signature.png", image.getvalue(), content_type="image/png")},
            format="multipart",
        )
        self.assertEqual(signature.status_code, 200, signature.data)
        outbox = len(mail.outbox)
        with self.captureOnCommitCallbacks(execute=True):
            signed = self.client.post(
                reverse("purchase-order-signing", args=[order.pk]), {"action": "sign"}, format="json",
            )
        self.assertEqual(signed.status_code, 200, signed.data)
        order.refresh_from_db()
        self.assertEqual(order.signing_state, "SIGNED")
        self.assertEqual(order.status, "DISPATCHED")
        self.assertGreater(len(mail.outbox), outbox)
        self.assert_audited(order)
        return order

    def supplier_confirms(self, order, supplier_user):
        client = self.as_user(supplier_user)
        acknowledged = client.post(reverse("supplier-purchase-order-acknowledge", args=[order.pk]), {"note": "Received"})
        self.assertEqual(acknowledged.status_code, 200, acknowledged.data)
        update = client.post(reverse("supplier-purchase-order-delivery-update-list", args=[order.pk]), {"status": "SCHEDULED"})
        self.assertIn(update.status_code, (200, 201), update.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "ACKNOWLEDGED")

    def receive(self, order, request):
        client = self.as_user(self.store)
        detail = client.get(reverse("stores-purchase-order-detail", args=[order.pk])).data
        lines = [{"po_line_key": line["po_line_key"], "received_qty": line["outstanding_qty"],
                  "accepted_qty": line["outstanding_qty"], "rejected_qty": 0} for line in detail["lines"]]
        draft = client.post(reverse("stores-receipt-list"),
                            {"purchase_order": order.pk, "delivery_type": "FULL", "lines": lines}, format="json")
        self.assertEqual(draft.status_code, 201, draft.data)
        receipt = GoodsReceipt.objects.get(pk=draft.data["id"])
        problem = client.post(reverse("stores-receipt-discrepancies", args=[receipt.pk]),
                              {"type": "OTHER", "description": "Scuffed packaging"}, format="json")
        self.assertEqual(problem.status_code, 201, problem.data)
        photo = client.post(reverse("stores-discrepancy-photos", args=[problem.data["id"]]),
                            {"file": SimpleUploadedFile("box.png", PNG, content_type="image/png")}, format="multipart")
        self.assertEqual(photo.status_code, 201, photo.data)
        with self.captureOnCommitCallbacks(execute=True):
            verified = client.post(reverse("stores-receipt-verify", args=[receipt.pk]))
        self.assertEqual(verified.status_code, 200, verified.data)
        order.refresh_from_db()
        request.refresh_from_db()
        self.assertEqual(order.receiving_status, PurchaseOrder.ReceivingStatus.RECEIVED)
        # Verifying the final receipt marks the request RECEIVED and, in the same
        # step, records the requester delivery, so it ends DELIVERED.
        self.assertEqual(request.status, Requisition.Status.DELIVERED)
        self.assertTrue(Delivery.objects.filter(requisition=request).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.user, event=NotificationEvent.DELIVERED).exists())
        self.assertTrue(DiscrepancyPhoto.objects.filter(discrepancy__receipt=receipt).exists())
        self.assert_audited(receipt)

    def pay(self, order, request, supplier):
        invoice = self.as_user(self.invoice_recorder).post(reverse("finance-invoice-list"), {
            "purchase_order": order.pk, "invoice_number": "P8-INV-1", "invoice_date": organisation_today(),
            "amount": str(order.total), "document": SimpleUploadedFile("invoice.pdf", b"%PDF-1.7 p8", content_type="application/pdf"),
        }, format="multipart")
        self.assertEqual(invoice.status_code, 201, invoice.data)
        record = SupplierInvoice.objects.get(pk=invoice.data["id"])
        verified = self.as_user(self.invoice_reviewer).post(reverse("finance-invoice-verify", args=[record.pk]), {}, format="json")
        self.assertEqual(verified.status_code, 200, verified.data)
        record.refresh_from_db()
        self.assertEqual(record.status, SupplierInvoice.Status.VERIFIED)
        self.assertTrue(Notification.objects.filter(recipient=self.invoice_recorder, event=NotificationEvent.INVOICE_DECISION).exists())
        self.assert_audited(record)
        paid = self.as_user(self.invoice_reviewer).post(reverse("finance-payment-confirm"), {
            "procurement_reference": f"REQ-{request.pk:04d}", "supplier_name": supplier.name, "amount": str(order.total),
            "payment_date": organisation_today(), "payment_method": "bank_transfer", "transaction_reference": "P8-PAY-1",
            "evidence": SimpleUploadedFile("receipt.pdf", b"%PDF-1.7 p8 receipt", content_type="application/pdf"),
        }, format="multipart")
        self.assertEqual(paid.status_code, 201, paid.data)
        payment = RequisitionPayment.objects.get(requisition=request)
        self.assertEqual(payment.amount, order.total)
        self.assert_audited(payment)

    def check_isolation(self, request, order, solicitation):
        client = self.as_user(self.outsider)
        mine = client.get(MY_BASE).data
        mine = mine["results"] if isinstance(mine, dict) else mine
        self.assertNotIn(request.pk, [row["id"] for row in mine])
        self.assertEqual(client.get(f"{MY_BASE}{request.pk}/").status_code, 404)
        self.assertEqual(client.get(reverse("purchase-order-detail", args=[order.pk])).status_code, 403)
        self.assertEqual(client.get(reverse("finance-invoice-list")).status_code, 403)
        stranger = Supplier.objects.create(name="P8 Stranger", email="p8-stranger@example.test", status=Supplier.Status.ACTIVE)
        stranger_user = role("p8-stranger", "Supplier")
        SupplierAccount.objects.create(user=stranger_user, supplier=stranger)
        client = self.as_user(stranger_user)
        self.assertEqual(client.get(reverse("supplier-rfq-list")).data, [])
        invitation = solicitation.invitations.get(supplier__email="p8-supplier@example.test")
        self.assertEqual(client.get(reverse("supplier-rfq-detail", args=[invitation.pk])).status_code, 404)
        self.assertEqual(client.get(reverse("supplier-purchase-order-detail", args=[order.pk])).status_code, 404)
        quote = order.quote
        if quote is not None:
            attachment = quote.attachments.get()
            url = reverse("supplier-quotation-attachment-download", kwargs={"quotation_id": quote.pk, "attachment_id": attachment.pk})
            self.assertEqual(client.get(url).status_code, 404)

    def test_p8_purchase_request_runs_from_request_to_payment(self):
        request = self.raise_request()
        self.approve_through_route(request)
        supplier, supplier_user = self.register_supplier()
        solicitation = self.source(request, supplier)
        quote_id = self.quote(supplier_user)
        # Not driven through the API: the clock. Responses open only after the
        # RFQ closes in seven days, so the remaining steps run eight days later.
        real_now = timezone.now
        with patch("django.utils.timezone.now", side_effect=lambda: real_now() + timedelta(days=8)):
            order = self.award_and_order(request, solicitation, quote_id, supplier)
            self.supplier_confirms(order, supplier_user)
            self.receive(order, request)
            self.pay(order, request, supplier)
            self.check_isolation(request, order, solicitation)
        modules = set(AuditLog.objects.values_list("module", flat=True))
        for module in ("requisitions", "suppliers", "finance"):
            self.assertIn(module, modules)
