"""Suppliers see their approved contracts in the portal and acknowledge them."""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.test import override_settings
from django.urls import reverse

from notifications.models import Notification
from suppliers.models import Supplier, SupplierAccount

from .tests import ContractWorkflowTests


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class SupplierContractPortalTests(ContractWorkflowTests):
    def setUp(self):
        super().setUp()
        self.login = get_user_model().objects.create_user(username="supplier-login", email="login@example.com")
        self.login.groups.add(Group.objects.get_or_create(name="Supplier")[0])
        SupplierAccount.objects.create(user=self.login, supplier=self.supplier, is_primary=True)

    def as_supplier(self):
        self.client.force_authenticate(self.login)

    def test_supplier_sees_only_its_approved_contracts(self):
        draft = self.create()
        with self.captureOnCommitCallbacks(execute=True):
            approved = self.approved()
        rival = Supplier.objects.create(name="Rival", email="rival@example.com")
        self.data["supplier"] = rival.pk
        with self.captureOnCommitCallbacks(execute=True):
            self.approved()

        self.assertTrue(any("Contract approved" in message.subject or approved.reference in message.subject for message in mail.outbox))
        self.assertTrue(any(self.supplier.email in message.to for message in mail.outbox))
        self.assertTrue(Notification.objects.filter(recipient=self.login, title="Contract approved").exists())

        self.as_supplier()
        listed = self.client.get(reverse("supplier-contract-list")).data
        self.assertEqual([row["id"] for row in listed], [approved.pk])
        self.assertEqual(listed[0]["documents"][0]["title"], "Agreement")
        self.assertEqual(self.client.get(reverse("supplier-contract-detail", args=[draft.pk])).status_code, 404)
        document = approved.documents.get()
        download = self.client.get(reverse("supplier-contract-document", args=[approved.pk, document.pk]))
        self.assertEqual(download.status_code, 200)

    def test_supplier_acknowledges_once_and_procurement_sees_it(self):
        contract = self.approved()
        self.as_supplier()
        url = reverse("supplier-contract-acknowledge", args=[contract.pk])
        response = self.client.post(url, {"note": "Accepted, starting Monday"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNotNone(response.data["supplier_acknowledged_at"])
        self.assertEqual(self.client.post(url, {}, format="json").status_code, 400)
        self.assertTrue(contract.events.filter(action="SUPPLIER_ACKNOWLEDGED").exists())

        self.client.force_authenticate(None)
        staff = self.client.get(reverse("contract-detail", args=[contract.pk])).data
        self.assertEqual(staff["supplier_acknowledgement_note"], "Accepted, starting Monday")

    def test_staff_cannot_use_the_supplier_endpoints(self):
        contract = self.approved()
        self.client.force_authenticate(get_user_model().objects.create_user(username="staff"))
        self.assertEqual(self.client.post(reverse("supplier-contract-acknowledge", args=[contract.pk])).status_code, 403)


for _name in dir(ContractWorkflowTests):
    if _name.startswith("test_"):
        setattr(SupplierContractPortalTests, _name, None)
