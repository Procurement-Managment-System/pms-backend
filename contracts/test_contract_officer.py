"""A contract officer is chosen per contract; procurement acts on every contract."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import override_settings
from django.urls import reverse

from core.workspace import assigned_workspaces
from notifications.models import Notification

from .models import Contract
from .tests import ContractWorkflowTests


def person(username, group=None):
    user = get_user_model().objects.create_user(username=username, first_name=username.title())
    if group:
        user.groups.add(Group.objects.get_or_create(name=group)[0])
    return user


class ContractOfficerTests(ContractWorkflowTests):
    def setUp(self):
        super().setUp()
        self.officer = person("officer")  # no role at all
        self.other = self.create()
        self.contract = self.create()
        self.assertEqual(self.upload(self.contract).status_code, 201)
        self.contract.contract_officer = self.officer
        self.contract.save(update_fields=["contract_officer"])

    def edit(self, contract, data):
        return self.client.patch(reverse("contract-detail", args=[contract.pk]),
                                 {**data, "reason": "Updated"}, format="json")

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_procurement_acts_on_contracts_it_did_not_draft_but_not_its_own(self):
        procurement = person("procurement", "Procurement Officer")
        self.client.force_authenticate(procurement)
        self.assertEqual(self.edit(self.contract, {"title": "Revised"}).status_code, 200)
        self.assertEqual(self.action(self.contract, "SUBMIT").status_code, 200)
        self.assertEqual(self.action(self.contract, "APPROVE").status_code, 200)
        self.contract.refresh_from_db()
        self.assertEqual((self.contract.title, self.contract.status), ("Revised", "APPROVED"))

        own = Contract.objects.create(**{**{k: v for k, v in self.data.items() if k not in ("supplier", "department")},
                                         "supplier": self.supplier, "department": self.department,
                                         "created_by": procurement})
        self.assertEqual(self.upload(own).status_code, 201)
        self.assertEqual(self.action(own, "SUBMIT").status_code, 200)
        self.assertEqual(self.action(own, "APPROVE").status_code, 400)

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_chosen_officer_manages_only_their_contract(self):
        self.client.force_authenticate(self.officer)
        listed = self.client.get(reverse("contract-list"))
        self.assertEqual([row["id"] for row in listed.data], [self.contract.pk])
        self.assertEqual(listed.data[0]["contract_officer_name"], "Officer")
        self.assertEqual(self.client.get(reverse("contract-detail", args=[self.other.pk])).status_code, 404)
        self.assertEqual(self.edit(self.other, {"title": "Not mine"}).status_code, 404)

        self.assertEqual(self.edit(self.contract, {"title": "Officer edit"}).status_code, 200)
        self.assertEqual(self.edit(self.contract, {"contract_officer": person("friend").pk}).status_code, 403)
        self.assertEqual(self.action(self.contract, "SUBMIT").status_code, 200)
        self.assertEqual(self.action(self.contract, "APPROVE").status_code, 200)
        self.assertEqual(self.client.post(reverse("contract-list"), self.data, format="json").status_code, 403)
        self.assertEqual(assigned_workspaces(self.officer)[0], "contract-officer")

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_someone_without_a_contract_has_no_access(self):
        self.client.force_authenticate(person("bystander"))
        self.assertEqual(self.client.get(reverse("contract-list")).status_code, 403)
        self.assertNotIn("contract-officer", assigned_workspaces(get_user_model().objects.get(username="bystander")))

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_procurement_chooses_staff_but_not_suppliers_and_the_officer_is_told(self):
        self.client.force_authenticate(person("procurement", "Procurement Officer"))
        supplier_login = person("supplier-login", "Supplier")
        choices = self.client.get(reverse("contract-officer-lookup")).data
        self.assertIn({"id": self.officer.pk, "name": "Officer"}, choices)
        self.assertNotIn(supplier_login.pk, [row["id"] for row in choices])
        self.assertEqual(self.edit(self.other, {"contract_officer": supplier_login.pk}).status_code, 400)

        self.assertEqual(self.edit(self.other, {"contract_officer": self.officer.pk}).status_code, 200)

        self.assertEqual(self.action(self.contract, "SUBMIT").status_code, 200)
        friend = person("friend")
        self.assertEqual(self.edit(self.contract, {"contract_officer": friend.pk}).status_code, 200)
        self.assertEqual(self.edit(self.contract, {"title": "Too late"}).status_code, 400)
        self.contract.refresh_from_db()
        self.assertEqual(self.contract.contract_officer, friend)
        self.assertTrue(Notification.objects.filter(recipient=self.officer, title="You are the contract officer").exists())


class MilestoneEditTests(ContractWorkflowTests):
    def milestone(self, contract, amount="100000.00"):
        response = self.client.post(reverse("contract-resource", args=[contract.pk, "milestones"]),
                                    {"title": "Term 1", "due_date": str(self.today), "amount": amount}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["id"]

    def change(self, contract, item, data):
        return self.client.patch(reverse("contract-milestone", args=[contract.pk, item]), data, format="json")

    def test_draft_milestones_can_be_edited_and_removed(self):
        contract = self.create()
        item = self.milestone(contract)
        response = self.change(contract, item, {"title": "Term 1 training", "amount": "250000.00"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["title"], "Term 1 training")
        self.assertEqual(self.change(contract, item, {"amount": "250000.01"}).status_code, 400)
        self.assertEqual(self.change(contract, item, {"due_date": str(self.today - timedelta(days=1))}).status_code, 400)
        self.assertTrue(contract.events.filter(action="MILESTONE_EDITED").exists())
        self.assertEqual(self.client.delete(reverse("contract-milestone", args=[contract.pk, item])).status_code, 204)
        self.assertFalse(contract.milestones.exists())

    def test_adding_cannot_exceed_the_contract_value(self):
        contract = self.create()
        self.milestone(contract, "200000.00")
        response = self.client.post(reverse("contract-resource", args=[contract.pk, "milestones"]),
                                    {"title": "Too much", "due_date": str(self.today), "amount": "60000.00"}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_approved_contract_milestones_change_but_are_not_removed(self):
        contract = self.create()
        item = self.milestone(contract)
        self.assertEqual(self.upload(contract).status_code, 201)
        self.assertEqual(self.action(contract, "SUBMIT").status_code, 200)
        self.assertEqual(self.action(contract, "APPROVE").status_code, 200)
        self.assertEqual(self.change(contract, item, {"title": "Renamed"}).status_code, 200)
        self.assertEqual(self.client.delete(reverse("contract-milestone", args=[contract.pk, item])).status_code, 400)


# Run only the tests above, not the inherited workflow tests a second time.
for _case in (ContractOfficerTests, MilestoneEditTests):
    for _name in dir(ContractWorkflowTests):
        if _name.startswith("test_"):
            setattr(_case, _name, None)
