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
    def test_manual_order_includes_only_selected_approved_lines(self):
        item = self.requisition.items.get()
        self.requisition.items.create(custom_name="Spare", quantity=1, estimated_unit_cost=10)
        url = reverse("requisition-purchase-order-generate", args=[self.requisition.pk])
        payload = {"supplier": self.suppliers[0].pk, "priced_items_only": True, "line_prices": []}
        self.assertEqual(self.client.post(url, payload, format="json").status_code, 400)
        payload["line_prices"] = [{"requisition_item": item.pk, "unit_price": "5.00"}]
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual([line["requisition_item"] for line in response.data["lines"]], [item.pk])
        self.assertEqual(response.data["total"], "10.00")

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_cfo_signature_dispatches_awarded_purchase_order_to_supplier(self):
        from django.core import mail
        from users.models import User

        solicitation = self.published()
        solicitation.closing_at = timezone.now() - timedelta(days=1)
        solicitation.published_at = timezone.now() - timedelta(days=2)
        solicitation.save(update_fields=["closing_at", "published_at"])
        invitation = solicitation.invitations.first()
        item = self.requisition.items.get()
        quote = SupplierQuote.objects.create(
            invitation=invitation, amount="20.00", response="Accepted offer",
            status=SupplierQuote.Status.AWARDED,
        )
        SupplierQuoteLine.objects.create(
            quote=quote, line_key="item-1", quantity=item.quantity,
            unit_price="10.00", line_total="20.00",
        )
        evaluation = BidEvaluation.objects.create(
            requisition=self.requisition, evaluated_by=self.officer,
            criteria="Price", score="90", recommendation="award",
        )
        award = Award.objects.create(
            solicitation=solicitation, requisition=self.requisition, winning_quote=quote,
            bid_evaluation=evaluation, awarded_by=self.officer, justification="Best offer",
            reference="AWARD-CFO-FLOW", status=Award.Status.FINALIZED,
            finalized_at=timezone.now(), finalized_by=self.officer,
        )

        self.client.force_authenticate(self.officer)
        created = self.client.post(
            reverse("requisition-purchase-order-generate", args=[self.requisition.pk]),
            {"supplier": invitation.supplier_id, "quote": quote.pk,
             "delivery_address": "School store", "terms": "As quoted"},
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        order = PurchaseOrder.objects.get(pk=created.data["id"])
        self.assertEqual(order.award_id, award.pk)

        store = User.objects.create_user(username="award-flow-store", email="store@example.test")
        store.groups.add(Group.objects.get_or_create(name="Store Manager")[0])
        finance = User.objects.create_user(username="award-flow-finance", email="finance@example.test")
        finance.groups.add(Group.objects.get_or_create(name="Finance")[0])
        cfo_user = User.objects.create_user(username="award-flow-cfo", email="cfo@example.test")
        cfo_user.groups.add(Group.objects.get_or_create(name="CFO")[0])

        requested = self.client.post(
            reverse("purchase-order-signing", args=[order.pk]), {"action": "request_cfo"}, format="json",
        )
        self.assertEqual(requested.status_code, 200, requested.data)
        self.assertEqual(requested.data["signing_state"], "PENDING_CFO")
        self.assertEqual(set(requested.data["distribution_recipient_ids"]), {store.pk, finance.pk})

        # The CFO has to be able to find and open the order waiting for them.
        self.client.force_authenticate(cfo_user)
        listed = self.client.get(reverse("purchase-order-list"))
        self.assertEqual(listed.status_code, 200, listed.data)
        rows = listed.data["results"] if isinstance(listed.data, dict) else listed.data
        self.assertIn(order.pk, [row["id"] for row in rows])
        detail = self.client.get(reverse("purchase-order-detail", args=[order.pk]))
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["signing_state"], "PENDING_CFO")
        self.assertEqual(self.client.get(reverse("purchase-order-document", args=[order.pk])).status_code, 200)

        image = BytesIO()
        Image.new("RGB", (80, 30), "white").save(image, format="PNG")
        signature = self.client.put(
            reverse("purchase-order-signature"),
            {"signature": SimpleUploadedFile("signature.png", image.getvalue(), content_type="image/png")},
            format="multipart",
        )
        self.assertEqual(signature.status_code, 200, signature.data)
        with patch("requisitions.orders.email_transport_configured", return_value=True), self.captureOnCommitCallbacks(execute=True):
            signed = self.client.post(
                reverse("purchase-order-signing", args=[order.pk]), {"action": "sign"}, format="json",
            )
        self.assertEqual(signed.status_code, 200, signed.data)
        order.refresh_from_db()
        self.assertEqual(order.signing_state, "SIGNED")
        self.assertEqual(order.delivery_status, PurchaseOrder.DeliveryStatus.SENT)
        supplier_email = next(message for message in mail.outbox if message.subject == f"Purchase Order {order.reference}")
        self.assertTrue(supplier_email.attachments)
        self.assertEqual(supplier_email.attachments[0].filename, f"{order.reference}.pdf")

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_service_purchase_order_does_not_enter_goods_receiving(self):
        from stores.services import po_line_progress

        requisition = self.requisition
        requisition.request_type = "services"
        requisition.save(update_fields=["request_type"])
        response = self.client.post(reverse("requisition-purchase-order-generate", args=[requisition.pk]), {
            "supplier": self.suppliers[0].pk, "delivery_address": "School", "terms": "As agreed",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        order = PurchaseOrder.objects.get(pk=response.data["id"])
        self.assertEqual(order.lines[0]["item_type"], "services")
        self.assertEqual(list(po_line_progress(order)), [])

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_mixed_award_creates_a_goods_only_purchase_order(self):
        from .models import Requisition, RequisitionItem
        from .services import requisition_item_type_error

        requisition = self.requisition
        requisition.request_type = Requisition.RequestType.MIXED
        requisition.save(update_fields=["request_type"])
        goods = requisition.items.get()
        goods.item_type = Requisition.RequestType.GOODS
        goods.save(update_fields=["item_type"])
        self.assertIsNotNone(requisition_item_type_error(requisition.request_type, [(goods.item_type, goods.catalogue_item)]))
        service = RequisitionItem.objects.create(
            requisition=requisition, custom_name="Installation", quantity=1,
            estimated_unit_cost="10.00", item_type=Requisition.RequestType.SERVICES,
        )
        self.assertIsNone(requisition_item_type_error(
            requisition.request_type, [(goods.item_type, goods.catalogue_item), (service.item_type, None)],
        ))
        solicitation = self.published()
        solicitation.closing_at = timezone.now() - timedelta(days=1)
        solicitation.published_at = timezone.now() - timedelta(days=2)
        solicitation.save(update_fields=["closing_at", "published_at"])
        invitation = solicitation.invitations.first()
        quote = SupplierQuote.objects.create(
            invitation=invitation, amount="25.00", response="Supply and install", status=SupplierQuote.Status.AWARDED,
        )
        for index, item in enumerate(solicitation.requirements["lots"][0]["items"], 1):
            price = 7 if item["name"] == service.display_name else 9
            SupplierQuoteLine.objects.create(
                quote=quote, line_key=f"item-{index}", quantity=item["quantity"],
                unit_price=price, line_total=price * item["quantity"],
            )
        evaluation = BidEvaluation.objects.create(
            requisition=requisition, evaluated_by=self.officer,
            criteria="Price", score="90", recommendation="award",
        )
        Award.objects.create(
            solicitation=solicitation, requisition=requisition, winning_quote=quote,
            bid_evaluation=evaluation, awarded_by=self.officer, justification="Best offer",
            reference="AWARD-MIXED", status=Award.Status.FINALIZED, finalized_at=timezone.now(),
        )
        readiness = RequisitionSerializer(requisition).data["purchase_order_award"]
        self.assertEqual(readiness["line_prices"], {goods.pk: "9.00"})
        self.assertEqual(readiness["requisition_quote_amount"], "18.00")
        response = self.client.post(reverse("requisition-purchase-order-generate", args=[requisition.pk]), {
            "supplier": invitation.supplier_id, "quote": quote.pk,
            "delivery_address": "School", "terms": "As agreed",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        order = PurchaseOrder.objects.get(pk=response.data["id"])
        self.assertEqual(str(order.total), "18.00")
        self.assertEqual([line["requisition_item"] for line in order.lines], [goods.pk])
        contract_ready = RequisitionSerializer(requisition).data["contract_award"]
        self.assertEqual(contract_ready["winning_quote_id"], quote.pk)
        today = timezone.localdate().isoformat()
        contract_data = {
            "requisition": requisition.pk, "title": "Installation", "kind": "SERVICES",
            "supplier": invitation.supplier_id, "department": requisition.department_id,
            "start_date": today, "end_date": today, "description": "Install the ordered goods",
        }
        from contracts.serializers import ContractSerializer

        rejected = ContractSerializer(data={**contract_data, "value": "25.00"})
        self.assertFalse(rejected.is_valid())
        self.assertIn("value", rejected.errors)
        contract = self.client.post(reverse("contract-generate", args=[requisition.pk]), {
            "start_date": today, "end_date": today,
        }, format="json")
        self.assertEqual(contract.status_code, 201, contract.data)
        self.assertEqual(contract.data["winning_quote"], quote.pk)
        self.assertEqual(contract.data["service_lines"][0]["requisition_item"], service.pk)


    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_grouped_rfq_generates_an_order_at_each_requisition_quote_total(self):
        second = self.make_requisition()
        second.status = self.requisition.status
        second.save(update_fields=["status"])
        draft = self.draft(requisitions=[self.requisition.pk, second.pk])
        self.assertEqual(draft.status_code, 201, draft.data)
        published = self.publish(draft.data["id"])
        self.assertEqual(published.status_code, 200, published.data)
        solicitation = self.requisition.solicitations.get()
        solicitation.closing_at = timezone.now() - timedelta(days=1)
        solicitation.published_at = timezone.now() - timedelta(days=2)
        solicitation.save(update_fields=["closing_at", "published_at"])
        invitation = solicitation.invitations.first()
        quote = SupplierQuote.objects.create(
            invitation=invitation, amount="34.00", response="Both lots", status=SupplierQuote.Status.AWARDED,
        )
        SupplierQuoteLine.objects.create(
            quote=quote, line_key="item-1", quantity=2, unit_price="9.00", line_total="18.00",
        )
        evaluation = BidEvaluation.objects.create(
            requisition=self.requisition, evaluated_by=self.officer,
            criteria="Price", score="90", recommendation="award",
        )
        award = Award.objects.create(
            solicitation=solicitation, requisition=self.requisition, winning_quote=quote,
            bid_evaluation=evaluation, awarded_by=self.officer, justification="Best offer",
            reference="AWARD-GROUPED", status=Award.Status.FINALIZED, finalized_at=timezone.now(),
        )
        payload = {
            "supplier": invitation.supplier_id, "quote": quote.pk,
            "delivery_address": "School", "terms": "As agreed",
        }
        second_url = reverse("requisition-purchase-order-generate", args=[second.pk])
        self.assertIsNone(RequisitionSerializer(second).data["purchase_order_award"])
        rejected = self.client.post(second_url, payload, format="json")
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertIn("line_prices", rejected.data)
        SupplierQuoteLine.objects.create(
            quote=quote, line_key="item-2", quantity=2, unit_price="8.00", line_total="16.00",
        )
        for requisition, price, total in [(self.requisition, "9.00", "18.00"), (second, "8.00", "16.00")]:
            item = requisition.items.get()
            readiness = RequisitionSerializer(requisition).data["purchase_order_award"]
            self.assertEqual(readiness["line_prices"], {item.pk: price})
            self.assertEqual(readiness["requisition_quote_amount"], total)
            url = reverse("requisition-purchase-order-generate", args=[requisition.pk])
            response = self.client.post(url, payload, format="json")
            self.assertEqual(response.status_code, 201, response.data)
            order = PurchaseOrder.objects.get(pk=response.data["id"])
            self.assertEqual(order.award_id, award.pk)
            self.assertEqual(str(order.total), total)
            self.assertEqual([line["requisition_item"] for line in order.lines], [item.pk])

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
            "award_id": award.pk,
            "award_reference": award.reference,
            "approved_by": award.finalized_by_id,
            "approved_by_name": "CFO approval recorded",
            "approved_at": award.finalized_at,
            "solicitation_id": solicitation.pk,
            "winning_quote_id": quote.pk,
            "supplier_id": invitation.supplier_id,
            "supplier_name": invitation.supplier.name,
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
        self.assertEqual(template["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.assertTrue(template["Content-Disposition"].endswith(f'{response.data["reference"]}.xlsx"'))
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
        self.assertIn("signing_state", unsigned_dispatch.data)
        from users.models import User
        store = User.objects.create_user(username='store-test', email='store@example.test')
        store.groups.add(Group.objects.get_or_create(name='Store Manager')[0])
        finance = User.objects.create_user(username='finance-test', email='finance@example.test')
        finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        cfo_user = User.objects.create_user(username='cfo-copy-test', email='cfo@example.test')
        cfo_user.groups.add(Group.objects.get_or_create(name='CFO')[0])
        rejected_direct_sign = self.client.post(
            reverse("purchase-order-signing", args=[order_id]), {"action": "sign"}, format="json",
        )
        self.assertEqual(rejected_direct_sign.status_code, 400, rejected_direct_sign.data)
        image = BytesIO()
        Image.new("RGB", (80, 30), "white").save(image, format="PNG")
        signature = SimpleUploadedFile("signature.png", image.getvalue(), content_type="image/png")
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
        requested = self.client.post(
            reverse("purchase-order-signing", args=[order_id]), {"action": "request_cfo"}, format="json",
        )
        self.assertEqual(requested.status_code, 200, requested.data)
        self.client.force_authenticate(cfo_user)
        result = self.client.put(reverse("purchase-order-signature"), {"signature": signature}, format="multipart")
        self.assertEqual(result.status_code, 200, result.data)
        with patch('requisitions.orders.email_transport_configured', return_value=True), self.captureOnCommitCallbacks(execute=True):
            signed = self.client.post(reverse("purchase-order-signing", args=[order_id]), {"action": "sign"}, format="json")
        self.assertEqual(signed.status_code, 200, signed.data)
        self.assertEqual(signed.data["signing_state"], "SIGNED")
        order = PurchaseOrder.objects.get(pk=order_id)
        self.assertEqual(order.delivery_status, PurchaseOrder.DeliveryStatus.SENT)
        signed_workbook = load_workbook(BytesIO(order.signed_document))
        self.assertEqual(len(signed_workbook.active._images), 1)
        signed_document = self.client.get(reverse("purchase-order-document", args=[order_id]))
        self.assertEqual(signed_document["Content-Type"], "application/pdf")
        self.assertTrue(signed_document.content.startswith(b"%PDF-1.4"))
        self.client.force_authenticate(self.officer)
        self.assertEqual(self.client.put(reverse("purchase-order-document", args=[order_id]), {"document": SimpleUploadedFile("order.xlsx", template.content)}, format="multipart").status_code, 400)
        duplicate_dispatch = self.client.post(
            reverse("purchase-order-dispatch", args=[order_id]), {"recipients": [store.pk]}, format="json",
        )
        self.assertEqual(duplicate_dispatch.status_code, 200, duplicate_dispatch.data)
        self.assertEqual(duplicate_dispatch.data["delivery_status"], PurchaseOrder.DeliveryStatus.SENT)
        from django.core import mail
        order_email = next(message for message in mail.outbox if message.subject == f"Purchase Order {order.reference}")
        self.assertEqual(set(order_email.bcc), {'store@example.test', 'finance@example.test'})
        self.client.force_authenticate(finance)
        self.assertEqual(self.client.get(reverse("purchase-order-document", args=[order_id])).status_code, 200)
        other_finance = User.objects.create_user(username='other-finance-test', email='other@example.test')
        other_finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        self.client.force_authenticate(other_finance)
        self.assertEqual(self.client.get(reverse("purchase-order-document", args=[order_id])).status_code, 403)
        self.assertEqual(self.client.get(reverse("purchase-order-detail", args=[order_id])).status_code, 403)

    def test_cfo_does_not_see_unsent_orders_outside_signing(self):
        from users.models import User
        order = PurchaseOrder.objects.create(requisition=self.requisition, supplier=self.suppliers[0],
            supplier_name=self.suppliers[0].name, supplier_email=self.suppliers[0].email,
            requisition_title=self.requisition.title, lines=[], total="20.00", delivery_address="School",
            terms="30 days", generated_by=self.officer)
        user = User.objects.create_user(username="draft-cfo")
        user.groups.add(Group.objects.get_or_create(name="CFO")[0])
        self.client.force_authenticate(user)
        listed = self.client.get(reverse("purchase-order-list"))
        rows = listed.data["results"] if isinstance(listed.data, dict) else listed.data
        self.assertNotIn(order.pk, [row["id"] for row in rows])
        self.assertEqual(self.client.get(reverse("purchase-order-detail", args=[order.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("purchase-order-document", args=[order.pk])).status_code, 403)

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
