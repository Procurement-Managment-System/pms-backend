from datetime import timedelta
from io import BytesIO

from django.utils import timezone
from django.urls import reverse
from openpyxl import load_workbook
from django.core.files.uploadedfile import SimpleUploadedFile
from django.contrib.auth.models import Group
from django.test import override_settings
from unittest.mock import patch
from PIL import Image

from .models import Award, BidEvaluation, PurchaseOrder, SupplierQuote, SupplierQuoteLine
from .serializers import RequisitionSerializer
from .tests import RequisitionTestBase, SolicitationSetup


class PurchaseOrderReadinessTests(SolicitationSetup, RequisitionTestBase):
    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_only_finalized_award_on_closed_sourcing_is_ready(self):
        solicitation = self.published()
        invitation = solicitation.invitations.first()
        quote = SupplierQuote.objects.create(invitation=invitation, amount="18.00", response="Offer")
        item = self.requisition.items.get()
        SupplierQuoteLine.objects.create(
            quote=quote, line_key="item-1", quantity=item.quantity, unit_price="9.00", line_total="18.00",
        )
        evaluation = BidEvaluation.objects.create(requisition=self.requisition, evaluated_by=self.officer,
                                                  criteria="Price", score="90", recommendation="award")
        award = Award.objects.create(solicitation=solicitation, requisition=self.requisition,
                                     winning_quote=quote, bid_evaluation=evaluation,
                                     awarded_by=self.officer, justification="Best offer", reference="AWARD-TEST")

        def readiness():
            return RequisitionSerializer(self.requisition).data["purchase_order_award"]

        self.assertIsNone(readiness())
        solicitation.published_at = timezone.now() - timedelta(days=2)
        solicitation.closing_at = timezone.now() - timedelta(days=1)
        solicitation.save(update_fields=["published_at", "closing_at"])
        self.assertIsNone(readiness())
        generate_url = reverse("requisition-purchase-order-generate", args=[self.requisition.pk])
        payload = {
            "supplier": invitation.supplier_id, "quote": quote.pk,
            "delivery_address": "School", "terms": "As agreed",
        }
        rejected_draft = self.client.post(generate_url, payload, format="json")
        self.assertEqual(rejected_draft.status_code, 400, rejected_draft.data)
        self.assertIn("quote", rejected_draft.data)
        award.status = Award.Status.FINALIZED
        award.finalized_at = timezone.now()
        award.save(update_fields=["status", "finalized_at"])
        self.assertIsNone(readiness())
        quote.status = SupplierQuote.Status.AWARDED
        quote.save(update_fields=["status"])
        self.assertEqual(readiness(), {
            "solicitation_id": solicitation.pk,
            "winning_quote_id": quote.pk,
            "supplier_id": invitation.supplier_id,
            "line_prices": {item.pk: "9.00"},
        })
        rejected_price = self.client.post(generate_url, {
            **payload, "line_prices": [{"requisition_item": item.pk, "unit_price": "10.00"}],
        }, format="json")
        self.assertEqual(rejected_price.status_code, 400, rejected_price.data)
        self.assertIn("line_prices", rejected_price.data)
        other_invitation = solicitation.invitations.exclude(pk=invitation.pk).first()
        other_quote = SupplierQuote.objects.create(
            invitation=other_invitation, amount="20.00", response="Other offer", reference="QUO-OTHER-TEST",
        )
        rejected_quote = self.client.post(generate_url, {
            **payload, "supplier": other_invitation.supplier_id, "quote": other_quote.pk,
        }, format="json")
        self.assertEqual(rejected_quote.status_code, 400, rejected_quote.data)
        self.assertIn("quote", rejected_quote.data)
        self.assertFalse(PurchaseOrder.objects.filter(requisition=self.requisition).exists())

        response = self.client.post(generate_url, payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(PurchaseOrder.objects.get(pk=response.data["id"]).award_id, award.pk)
        template = self.client.get(reverse("purchase-order-template", args=[response.data["id"]]))
        self.assertEqual(template.status_code, 200)
        sheet = load_workbook(BytesIO(template.content)).active
        self.assertEqual(sheet["C12"].value, "SPECIFICATION")
        self.assertEqual(sheet["B13"].value, self.requisition.items.first().display_name)
        self.assertEqual(sheet["F13"].value, 9)
        self.assertEqual(sheet["G14"].value, 18)
        self.requisition.refresh_from_db()
        self.assertIsNone(readiness())

        order_id = response.data["id"]
        unsigned_dispatch = self.client.post(reverse("purchase-order-dispatch", args=[order_id]))
        self.assertEqual(unsigned_dispatch.status_code, 400)
        image = BytesIO()
        Image.new("RGB", (80, 30), "white").save(image, format="PNG")
        signature = SimpleUploadedFile("signature.png", image.getvalue(), content_type="image/png")
        result = self.client.put(reverse("purchase-order-signature"), {"signature": signature}, format="multipart")
        self.assertEqual(result.status_code, 200, result.data)
        changed = load_workbook(BytesIO(template.content))
        changed.active['D13'] = 100
        changed_file = BytesIO()
        changed.save(changed_file)
        invalid = SimpleUploadedFile("order.xlsx", changed_file.getvalue())
        self.assertEqual(self.client.put(reverse("purchase-order-document", args=[order_id]), {"document": invalid}, format="multipart").status_code, 400)
        completed = load_workbook(BytesIO(template.content))
        completed.active['C13'] = 'Approved product specification'
        completed.active['A17'] = 'Payment within 30 days'
        completed_file = BytesIO()
        completed.save(completed_file)
        document = SimpleUploadedFile("order.xlsx", completed_file.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        uploaded = self.client.put(reverse("purchase-order-document", args=[order_id]), {"document": document}, format="multipart")
        self.assertEqual(uploaded.status_code, 200, uploaded.data)
        self.assertEqual(uploaded.data['lines'][0]['details'], 'Approved product specification')
        self.assertEqual(uploaded.data['terms'], 'Payment within 30 days')
        signed = self.client.post(reverse("purchase-order-signing", args=[order_id]), {"action": "sign"}, format="json")
        self.assertEqual(signed.status_code, 200, signed.data)
        self.assertEqual(signed.data["signing_state"], "SIGNED")
        signed_document = self.client.get(reverse("purchase-order-document", args=[order_id]))
        self.assertEqual(len(load_workbook(BytesIO(signed_document.content)).active._images), 1)
        self.assertEqual(self.client.put(reverse("purchase-order-document", args=[order_id]), {"document": SimpleUploadedFile("order.xlsx", template.content)}, format="multipart").status_code, 400)
        from users.models import User
        store = User.objects.create_user(username='store-test', email='store@example.test')
        store.groups.add(Group.objects.get_or_create(name='Store Manager')[0])
        finance = User.objects.create_user(username='finance-test', email='finance@example.test')
        finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        cfo_user = User.objects.create_user(username='cfo-copy-test', email='cfo@example.test')
        cfo_user.groups.add(Group.objects.get_or_create(name='CFO')[0])
        self.assertEqual(self.client.post(reverse("purchase-order-dispatch", args=[order_id]), {"recipients": [store.pk]}, format="json").status_code, 400)
        with patch('requisitions.orders.email_transport_configured', return_value=True), self.captureOnCommitCallbacks(execute=True):
            dispatched = self.client.post(reverse("purchase-order-dispatch", args=[order_id]), {"recipients": [store.pk, finance.pk]}, format="json")
        self.assertEqual(dispatched.status_code, 200, dispatched.data)
        from django.core import mail
        order_email = next(message for message in mail.outbox if message.attachments and message.attachments[0][0].endswith('.xlsx'))
        self.assertEqual(set(order_email.bcc), {'store@example.test', 'finance@example.test', 'cfo@example.test'})
        self.client.force_authenticate(finance)
        self.assertEqual(self.client.get(reverse("purchase-order-document", args=[order_id])).status_code, 200)
        other_finance = User.objects.create_user(username='other-finance-test', email='other@example.test')
        other_finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        self.client.force_authenticate(other_finance)
        self.assertEqual(self.client.get(reverse("purchase-order-document", args=[order_id])).status_code, 403)
        self.assertEqual(self.client.get(reverse("purchase-order-detail", args=[order_id])).status_code, 403)

    def test_cfo_signing_requires_designated_role(self):
        from .models import PurchaseOrder
        from users.models import User
        order = PurchaseOrder.objects.create(requisition=self.requisition, supplier=self.suppliers[0],
            supplier_name=self.suppliers[0].name, supplier_email=self.suppliers[0].email,
            requisition_title=self.requisition.title, lines=[], total="20.00", delivery_address="School",
            terms="30 days", generated_by=self.officer)
        user = User.objects.create_user(username="test-cfo")
        user.groups.add(Group.objects.get_or_create(name="CFO")[0])
        requested = self.client.post(reverse("purchase-order-signing", args=[order.pk]), {"action": "request_cfo"}, format="json")
        self.assertEqual(requested.status_code, 200, requested.data)
        self.assertEqual(requested.data["signing_state"], "PENDING_CFO")
        self.assertEqual(self.client.post(reverse("purchase-order-signing", args=[order.pk]), {"action": "sign"}, format="json").status_code, 403)
        self.client.force_authenticate(user)
        image = BytesIO()
        Image.new("RGB", (80, 30), "white").save(image, format="PNG")
        self.assertEqual(self.client.put(reverse("purchase-order-signature"), {"signature": SimpleUploadedFile("signature.png", image.getvalue(), content_type="image/png")}, format="multipart").status_code, 200)
        signed = self.client.post(reverse("purchase-order-signing", args=[order.pk]), {"action": "sign"}, format="json")
        self.assertEqual(signed.status_code, 200, signed.data)
        self.assertEqual(signed.data["signing_state"], "SIGNED")
