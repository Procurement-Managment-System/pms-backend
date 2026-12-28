"""A catalogue requisition from submission to payment, over the HTTP API.

Covers what happens after the approver approves: the approved group becomes an
approved fulfilment requisition, which procurement sources, orders, receives
and pays like any approved request. The reviewer and the approver are attached
to no school or shop, so they act for every school.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from approvals.models import ApprovalRule
from catalogue.models import CatalogueCategory, CatalogueItem
from configuration.models import WorkflowRoute
from deliveries.models import Delivery
from departments.models import DepartmentMembership, School
from requisitions.models import Requisition, RequisitionPayment
from requisitions.tests import make_user
from shared_auth.models import AuthIdentity

from . import test_e2e_lifecycle as legacy

ISSUER = "https://auth.example.test"


def grant(user, *, review=False, approve=False):
    from shared_auth.authorization import APPROVE_PERMISSION, REQUEST_CLASS_PERMISSIONS, REVIEW_PERMISSION
    duties = {REVIEW_PERMISSION} if review else set()
    duties |= {APPROVE_PERMISSION} if approve else set()
    classes = [code for (duty, _), code in REQUEST_CLASS_PERMISSIONS.items() if duty in duties]
    AuthIdentity.objects.create(user=user, issuer=ISSUER, subject=user.username, can_review_requests=review,
                                can_approve_requests=approve, grants_checked_at=timezone.now(), permission_codes=classes)
    return user


@override_settings(OIDC_ISSUER=ISSUER, CATALOGUE_FINANCE_STEP=False)
class CatalogueLifecycleTests(legacy.P8LifecycleTests):
    # The legacy lifecycle runs in its own class; this one runs the catalogue lifecycle.
    test_p8_purchase_request_runs_from_request_to_payment = None

    def setUp(self):
        super().setUp()
        # Catalogue requests take their route from reviewers and approvers, not legacy stages.
        WorkflowRoute.objects.all().delete()
        ApprovalRule.objects.all().delete()
        self.school = School.objects.create(name="Lifecycle school", code="LIFE-SCHOOL")
        DepartmentMembership.objects.create(user=self.user, school=self.school, is_primary=True)
        grant(self.user)
        self.reviewer = grant(make_user("lifecycle-reviewer"), review=True)
        self.approver = grant(make_user("lifecycle-approver"), approve=True)
        self.approver.groups.add(Group.objects.get_or_create(name="Head of School")[0])
        goods = CatalogueCategory.objects.create(name="Furniture", code="LIFE-F", type="goods")
        self.chair = CatalogueItem.objects.create(
            name="Lab chair", code="LIFE-CHAIR", unit="Each", type="goods", category=goods.name,
            category_record=goods, unit_price=Decimal("20.00"))

    def call(self, user, url, data=None, method="post"):
        self.client.force_authenticate(user)
        return getattr(self.client, method)(url, data or {}, format="json")

    def submit_catalogue_request(self, **fields):
        created = self.call(self.user, reverse("requisition-list"), {
            "routing_mode": "catalogue", "school": self.school.pk, "classification": "academic", "title": "Lab chairs", "request_type": "goods",
            **fields,
            "required_date": (timezone.localdate() + timedelta(days=40)).isoformat(),
            "items": [{"catalogue_item": self.chair.pk, "item_type": "goods", "quantity": 3, "unit": "Each",
                       "notes": "Stackable, steel frame"}]})
        self.assertEqual(created.status_code, 201, created.data)
        parent = Requisition.objects.get(pk=created.data["id"])
        submitted = self.call(self.user, reverse("requisition-submit", args=[parent.pk]))
        self.assertEqual(submitted.status_code, 200, submitted.data)
        parent.refresh_from_db()
        self.assertEqual(parent.status, "SUBMITTED")
        return parent

    def review_and_approve(self, parent, reviewer=None):
        reviewer = reviewer or self.reviewer
        group = parent.approval_groups.get()
        task = group.review_tasks.get()
        self.assertEqual(self.call(reviewer, reverse("catalogue-review-task", args=[task.pk, "claim"])).status_code, 200)
        reviewed = self.call(reviewer, reverse("catalogue-review-task", args=[task.pk, "decision"]),
                             {"action": "approve", "reason": "", "revision": task.revision})
        self.assertEqual(reviewed.status_code, 200, reviewed.data)
        group.refresh_from_db()
        self.assertEqual(group.status, "PENDING")
        claimed = self.call(self.approver, reverse("catalogue-approval-group", args=[group.pk, "claim"]))
        self.assertEqual(claimed.status_code, 200, claimed.data)
        approved = self.call(self.approver, reverse("catalogue-approval-group", args=[group.pk, "decision"]),
                             {"action": "approve", "revision": group.revision})
        self.assertEqual(approved.status_code, 200, approved.data)
        parent.refresh_from_db()
        self.assertEqual(parent.status, "COMPLETED")
        child = parent.fulfilment_requests.get()
        self.assertEqual(child.status, Requisition.Status.APPROVED)
        self.assertEqual(child.requester, self.user)
        self.assertEqual([(item.catalogue_item_id, item.quantity) for item in child.items.all()], [(self.chair.pk, 3)])
        return child

    def test_catalogue_request_runs_from_approval_to_payment(self):
        parent = self.submit_catalogue_request()
        child = self.review_and_approve(parent)
        supplier, supplier_user = self.register_supplier()
        solicitation = self.source(child, supplier)
        quote_id = self.quote(supplier_user)
        real_now = timezone.now
        with patch("django.utils.timezone.now", side_effect=lambda: real_now() + timedelta(days=8)):
            order = self.award_and_order(child, solicitation, quote_id, supplier)
            self.supplier_confirms(order, supplier_user)
            self.receive(order, child)
            self.assertTrue(Delivery.objects.filter(requisition=child).exists())
            self.pay(order, child, supplier)
        self.assertEqual(RequisitionPayment.objects.get(requisition=child).amount, order.total)
        parent.refresh_from_db()
        self.assertEqual(parent.status, "COMPLETED")

    def test_procurement_cannot_spend_more_than_the_approved_lines(self):
        from rest_framework.exceptions import ValidationError
        from requisitions.catalogue_workflow import validate_fulfilment

        child = self.review_and_approve(self.submit_catalogue_request())
        # Approved: 3 chairs at the catalogue price of 20.00.
        validate_fulfilment(child, Decimal("60.00"), "goods")
        with self.assertRaisesMessage(ValidationError, "exceeds the approved lines"):
            validate_fulfilment(child, Decimal("60.01"), "goods")

    def test_non_academic_department_request_runs_to_payment_through_its_department(self):
        from departments.models import Department
        from requisitions.models import PurchaseOrder
        estates = Department.objects.create(name="Estates", code="LIFE-EST")
        it = Department.objects.create(name="IT", code="LIFE-IT")
        estates.campuses.add(self.school)
        DepartmentMembership.objects.create(user=self.user, school=self.school, department=estates)
        # Reviewers placed in departments at the school: only the request's department reviews it.
        head = grant(make_user("estates-head"), review=True)
        DepartmentMembership.objects.create(user=head, school=self.school, department=estates)
        outsider = grant(make_user("it-head"), review=True)
        DepartmentMembership.objects.create(user=outsider, school=self.school, department=it)

        parent = self.submit_catalogue_request(classification="non_academic", department=estates.pk)
        self.assertEqual(parent.department, estates)
        task = parent.approval_groups.get().review_tasks.get()
        self.assertEqual(self.call(outsider, reverse("catalogue-review-task", args=[task.pk, "claim"])).status_code, 403)
        child = self.review_and_approve(parent, reviewer=head)
        self.assertEqual(child.department, estates)

        supplier, supplier_user = self.register_supplier()
        solicitation = self.source(child, supplier)
        quote_id = self.quote(supplier_user)
        real_now = timezone.now
        with patch("django.utils.timezone.now", side_effect=lambda: real_now() + timedelta(days=8)):
            order = self.award_and_order(child, solicitation, quote_id, supplier)
            self.supplier_confirms(order, supplier_user)
            self.receive(order, child)
            self.pay(order, child, supplier)
        self.assertEqual(PurchaseOrder.objects.get(pk=order.pk).department_name, "Estates")
        self.assertEqual(RequisitionPayment.objects.get(requisition=child).amount, order.total)
