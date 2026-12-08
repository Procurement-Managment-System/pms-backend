"""Budget Holder acceptance cases through the normal request and reporting APIs."""

from decimal import Decimal

from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from catalogue.models import CatalogueCategory
from configuration.budget_alerts import process_budget_alerts
from configuration.models import BudgetItem, BudgetLine, SystemSetting, WorkflowRoute, WorkflowRouteStage
from core.testing import TemporaryMediaMixin
from departments.models import CostCenter, Department, DepartmentMembership, School
from notifications.models import Notification

from .models import Requisition
from .tests import BASE, MY_BASE, REVIEW_BASE, BudgetHolderApprovalSetup, RequisitionTestBase, pdf


class BudgetHolderWorkflowTests(BudgetHolderApprovalSetup, TemporaryMediaMixin, APITestCase):
    payload = RequisitionTestBase.payload

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(None)
        self.head_level = ApprovalLevel.objects.create(name="Head review", role="Department Head", order=0)
        WorkflowRouteStage.objects.create(
            route=self.route, name="Department Head", order=0, approval_level=self.head_level,
        )
        for user in (self.user, self.holder):
            DepartmentMembership.objects.create(user=user, department=self.department, is_active=True)

    def as_user(self, user):
        self.client.force_login(user)
        return self.client

    def create_and_submit(self, *, requester=None, quantity=5, attachments=False, school=None):
        self.as_user(requester or self.user)
        payload = self.payload(
            justification="Replace worn laboratory chairs.",
            items=[{"catalogue_item": self.goods_item.pk, "quantity": quantity, "estimated_unit_cost": "10.00"}],
        )
        if school is not None:
            payload["campus"] = school.name
        response = self.client.post(MY_BASE, payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        pk = response.data["id"]
        if attachments:
            uploaded = self.client.post(f"{MY_BASE}{pk}/attachments/", {"file": pdf()}, format="multipart")
            self.assertEqual(uploaded.status_code, 201, uploaded.data)
        submitted = self.client.post(f"{MY_BASE}{pk}/submit/")
        self.assertEqual(submitted.status_code, 200, submitted.data)
        return pk

    def head_approve(self, pk):
        response = self.as_user(self.head).post(f"{BASE}{pk}/approve/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["current_level"], self.budget_level.pk)

    def test_return_correct_resubmit_approve_and_finance_continues(self):
        pk = self.create_and_submit(attachments=True)
        self.head_approve(pk)
        review = self.as_user(self.holder).get(f"{REVIEW_BASE}{pk}/")
        self.assertEqual(review.status_code, 200, review.data)
        self.assertEqual(review.data["requester"], self.user.pk)
        self.assertEqual(review.data["department"], self.department.pk)
        self.assertEqual(review.data["justification"], "Replace worn laboratory chairs.")
        self.assertEqual(Decimal(review.data["items"][0]["quantity"]), Decimal(5))
        self.assertEqual(Decimal(review.data["items"][0]["estimated_unit_cost"]), Decimal("10.00"))
        self.assertEqual(review.json()["items"][0]["estimated_unit_cost"], "10.00")
        self.assertIsInstance(review.json()["estimated_total"], str)
        self.assertEqual(review.data["attachments"][0]["original_name"], "quote.pdf")
        self.assertEqual(review.data["department_budget"]["available_after_request"], "50.00")

        returned = self.client.post(f"{BASE}{pk}/return/", {"reason": "Order three chairs this term."}, format="json")
        self.assertEqual(returned.status_code, 200, returned.data)
        self.assertEqual(returned.data["status"], Requisition.Status.RETURNED_FOR_REVISION)
        self.as_user(self.user)
        updated = self.client.patch(f"{MY_BASE}{pk}/", {"items": [{
            "catalogue_item": self.goods_item.pk, "quantity": 3, "estimated_unit_cost": "10.00",
        }]}, format="json")
        self.assertEqual(updated.status_code, 200, updated.data)
        resubmitted = self.client.post(f"{MY_BASE}{pk}/submit/")
        self.assertEqual(resubmitted.status_code, 200, resubmitted.data)

        self.head_approve(pk)
        approved = self.as_user(self.holder).post(f"{BASE}{pk}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data["budget_reserved_amount"], "30.00")
        validation = self.as_user(self.finance_user).post(f"{BASE}{pk}/finance-budget-validation/")
        self.assertIn(validation.status_code, (200, 201), validation.data)
        approved = self.client.post(f"{BASE}{pk}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data["status"], Requisition.Status.APPROVED)

    def test_rejection_requires_a_reason_and_notifies_requester(self):
        pk = self.create_and_submit()
        self.head_approve(pk)
        self.as_user(self.holder)
        self.assertEqual(self.client.post(f"{BASE}{pk}/reject/").status_code, 400)
        response = self.client.post(f"{BASE}{pk}/reject/", {"reason": "No allocation for this purchase."}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Requisition.Status.REJECTED)
        notice = Notification.objects.get(recipient=self.user, title="Requisition rejected")
        self.assertIn("No allocation for this purchase.", notice.message)

    def test_over_budget_request_enters_independent_exception_route(self):
        route = WorkflowRoute.objects.create(
            name="Independent budget exception", code="BH-E2E-EX", requisition_type="goods", is_exception_path=True,
        )
        WorkflowRouteStage.objects.create(route=route, name="Budget", order=1, approval_level=self.budget_level)
        WorkflowRouteStage.objects.create(route=route, name="Finance", order=2, approval_level=self.finance_level)
        pk = self.create_and_submit(quantity=11)
        self.head_approve(pk)
        detail = self.as_user(self.holder).get(f"{REVIEW_BASE}{pk}/")
        self.assertTrue(detail.data["department_budget"]["requires_exception"])
        self.assertFalse(detail.data["can_approve"])
        self.assertEqual(detail.data["approval_blocked_reason"], "The available budget does not cover this request.")
        referred = self.client.post(
            f"{BASE}{pk}/budget-exception/", {"reason": "Purchase exceeds the allocated budget."}, format="json",
        )
        self.assertEqual(referred.status_code, 200, referred.data)
        self.assertEqual(
            self.review_as(self.holder, pk)["approval_blocked_reason"],
            "A budget exception was requested, so Finance must review this request first.",
        )
        self.as_user(self.finance_user)
        queue = self.client.get(f"{BASE}budget-exceptions/")
        self.assertIn(pk, [row["id"] for row in queue.data["requests"]])
        authorized = self.client.post(f"{BASE}{pk}/authorize-exception/", {
            "workflow_route": route.pk, "reason": "Review under the independent exception workflow.",
        }, format="json")
        self.assertEqual(authorized.status_code, 200, authorized.data)
        self.assertEqual(authorized.data["workflow_route"], route.pk)
        self.assertIsNone(authorized.data["budget_reserved_amount"])

    def test_holder_cannot_approve_their_own_request(self):
        pk = self.create_and_submit(requester=self.holder)
        self.head_approve(pk)
        response = self.as_user(self.holder).post(f"{BASE}{pk}/approve/")
        self.assertEqual(response.status_code, 403)

    def review_as(self, user, pk):
        response = self.as_user(user).get(f"{REVIEW_BASE}{pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_approval_blocked_reason_is_null_when_the_holder_can_approve(self):
        pk = self.create_and_submit()
        self.head_approve(pk)
        data = self.review_as(self.holder, pk)
        self.assertIn("approve", data["available_actions"])
        self.assertIsNone(data["approval_blocked_reason"])

    def test_approval_blocked_reason_explains_the_holder_submitted_the_request(self):
        pk = self.create_and_submit(requester=self.holder)
        self.head_approve(pk)
        data = self.review_as(self.holder, pk)
        reason = "You submitted this request, so you cannot approve it (segregation of duties)."
        self.assertNotIn("approve", data["available_actions"])
        self.assertEqual(data["approval_blocked_reason"], reason)
        response = self.client.post(f"{BASE}{pk}/approve/")
        self.assertEqual((response.status_code, response.data["detail"]), (403, reason))

    def test_approval_blocked_reason_explains_the_holder_acted_at_another_stage(self):
        self.department.head = self.holder
        self.department.save(update_fields=["head"])
        pk = self.create_and_submit()
        approved = self.as_user(self.holder).post(f"{BASE}{pk}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data["current_level"], self.budget_level.pk)
        data = self.review_as(self.holder, pk)
        reason = (
            "You already acted on this request at another approval stage, "
            "so you cannot approve it (segregation of duties)."
        )
        self.assertNotIn("approve", data["available_actions"])
        self.assertEqual(data["approval_blocked_reason"], reason)
        response = self.client.post(f"{BASE}{pk}/approve/")
        self.assertEqual((response.status_code, response.data["detail"]), (403, reason))

    def test_approval_blocked_reason_explains_the_approval_limit(self):
        self.budget_level.approval_limit = "40.00"
        self.budget_level.save(update_fields=["approval_limit"])
        pk = self.create_and_submit()
        self.head_approve(pk)
        data = self.review_as(self.holder, pk)
        reason = "The request total of UGX 50.00 is above your approval limit of UGX 40.00."
        self.assertNotIn("approve", data["available_actions"])
        self.assertEqual(data["approval_blocked_reason"], reason)
        response = self.client.post(f"{BASE}{pk}/approve/")
        self.assertEqual((response.status_code, response.data["detail"]), (403, reason))

    def test_approval_blocked_reason_explains_the_request_is_not_at_the_holders_stage(self):
        pk = self.create_and_submit()
        self.head_approve(pk)
        approved = self.as_user(self.holder).post(f"{BASE}{pk}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data["current_level"], self.finance_level.pk)
        data = self.review_as(self.holder, pk)
        reason = "This request is not at your approval stage."
        self.assertNotIn("approve", data["available_actions"])
        self.assertEqual(data["approval_blocked_reason"], reason)
        response = self.client.post(f"{BASE}{pk}/approve/")
        self.assertEqual((response.status_code, response.data["detail"]), (403, reason))

    def test_approval_blocked_reason_explains_finance_must_validate_first(self):
        pk = self.create_and_submit()
        self.head_approve(pk)
        approved = self.as_user(self.holder).post(f"{BASE}{pk}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)
        data = self.review_as(self.finance_user, pk)
        self.assertEqual(data["available_actions"][0], "validate_budget")
        self.assertNotIn("approve", data["available_actions"])
        self.assertEqual(
            data["approval_blocked_reason"], "Validate the budget before approving this requisition.",
        )

    def test_finance_budget_queue_has_same_scope_as_full_review_queue(self):
        pk = self.create_and_submit()
        self.head_approve(pk)
        approved = self.as_user(self.holder).post(f'{BASE}{pk}/approve/')
        self.assertEqual(approved.status_code, 200, approved.data)
        client = self.as_user(self.finance_user)
        full = client.get('/api/finance/review/')
        summary = client.get('/api/finance/review/?summary=budget')
        self.assertEqual(full.status_code, 200, full.data)
        self.assertEqual(summary.status_code, 200, summary.data)
        self.assertEqual([row['id'] for row in summary.data['results']], [row['id'] for row in full.data['results']])
        row = summary.data['results'][0]
        self.assertEqual(row['id'], pk)
        self.assertTrue(row['can_review'])
        self.assertNotIn('items', row)
        self.assertNotIn('attachments', row)

    def test_approval_blocked_reason_explains_missing_item_costs(self):
        pk = self.create_and_submit()
        self.head_approve(pk)
        Requisition.objects.get(pk=pk).items.update(estimated_unit_cost=None)
        data = self.review_as(self.holder, pk)
        self.assertNotIn("approve", data["available_actions"])
        self.assertEqual(
            data["approval_blocked_reason"],
            "Every item needs a positive quantity and estimated cost before approval.",
        )

    def test_holder_from_another_cost_centre_cannot_see_or_act(self):
        pk = self.create_and_submit()
        self.head_approve(pk)
        other = Department.objects.create(name="Outside", code="E2E-OUT")
        self.other_user.groups.add(self.holder.groups.get())
        CostCenter.objects.create(name="Outside cost centre", code="E2E-OUT-CC", department=other, owner=self.other_user)
        self.as_user(self.other_user)
        self.assertEqual(self.client.get(f"{REVIEW_BASE}{pk}/").status_code, 404)
        self.assertNotIn(pk, [row["id"] for row in self.client.get(REVIEW_BASE).data["results"]])
        self.assertEqual(self.client.post(f"{BASE}{pk}/approve/").status_code, 404)

    def test_configured_usage_threshold_alert_is_visible_to_the_holder(self):
        school = School.objects.create(name="Kampala", code="KLA", owner=self.holder)
        self.department.campuses.add(school)
        self.center.campus = school.name
        self.center.save(update_fields=["campus"])
        membership = DepartmentMembership.objects.get(user=self.user, department=self.department)
        membership.school = school
        membership.is_primary = True
        membership.save(update_fields=["school", "is_primary"])
        category = CatalogueCategory.objects.create(name="Furniture", code="E2E-FURN")
        self.goods_item.unit = "chair"
        self.goods_item.category_record = category
        self.goods_item.save(update_fields=["unit", "category_record"])
        line = BudgetLine.objects.create(allocation=self.allocation, code="CHAIRS", name="Chairs", amount="100.00")
        BudgetItem.objects.create(
            line=line, school=school, catalogue_item=self.goods_item, category=category,
            start_date=self.year.start_date, end_date=self.year.end_date, unit="chair",
            unit_cost="10.00", maximum_quantity=10, amount="100.00",
        )
        SystemSetting.objects.update_or_create(
            key="budget.alert_high_usage_percent",
            defaults={"label": "High budget usage threshold (%)", "value": "55", "value_type": "decimal"},
        )
        pk = self.create_and_submit(quantity=6, school=school)
        self.head_approve(pk)
        approved = self.as_user(self.holder).post(f"{BASE}{pk}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(process_budget_alerts(), 1)
        notices = self.client.get("/api/notifications/").data["results"]
        self.assertIn("High budget usage", {notice["title"] for notice in notices})

    def test_report_totals_match_the_approved_reservation(self):
        pk = self.create_and_submit(quantity=3)
        self.head_approve(pk)
        approved = self.as_user(self.holder).post(f"{BASE}{pk}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)
        report = self.client.post("/api/reports/", {"report_type": "department_spending"}, format="json")
        self.assertEqual(report.status_code, 201, report.data)
        summaries = {row["name"]: row["amount"] for row in report.data["results"] if row["record_type"] == "summary"}
        self.assertEqual(summaries["Allocated"], "100.00")
        self.assertEqual(summaries["Committed"], "30.00")
        self.assertEqual(summaries["Available"], "70.00")
