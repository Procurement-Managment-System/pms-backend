"""A Budget Holder (head of school) sees, acts on and hears about only their own school(s)."""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.utils import timezone
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel, Delegation
from catalogue.models import CatalogueCategory, CatalogueItem
from configuration.models import (
    BudgetAllocation, BudgetItem, BudgetLine, EscalationRule, FinancialYear, WorkflowRoute, WorkflowRouteStage,
)
from configuration.services import organisation_today
from departments.models import CostCenter, Department, School
from notifications.models import Notification, NotificationEvent
from notifications.services import process_finance_notifications
from suppliers.models import Supplier

from .models import ItemBudgetReservation, PurchaseOrder, Requisition, RequisitionItem
from .services import approval_limit_reason, notify_emergency_approvers

User = get_user_model()
BASE = "/api/requisitions/"


def user_in(name, *groups):
    user = User.objects.create_user(username=name, password="pass12345")
    for group in groups:
        user.groups.add(Group.objects.get_or_create(name=group)[0])
    return user


class SchoolScopeSetup:
    """Schools A, B and C share one department; each head holds that school's centre."""

    def setUp(self):
        super().setUp()
        self.holder_a = user_in("head-a", "Budget Holder")
        self.holder_b = user_in("head-b", "Budget Holder")
        self.holder_c = user_in("head-c", "Budget Holder")
        self.finance = user_in("school-finance", "Finance")
        self.requester = user_in("school-requester")
        self.school_a = School.objects.create(name="Alpha School", code="ALPHA", owner=self.holder_a)
        self.school_b = School.objects.create(name="Beta School", code="BETA", owner=self.holder_b)
        self.school_c = School.objects.create(name="Gamma School", code="GAMMA", owner=self.holder_c)
        # One department name at three schools: the case the department alone cannot separate.
        self.science = Department.objects.create(name="Shared Science", code="SSCI")
        self.science.campuses.set([self.school_a, self.school_b, self.school_c])
        # A department where only School B has a cost centre.
        self.arts = Department.objects.create(name="Shared Arts", code="SART")
        self.arts.campuses.set([self.school_a, self.school_b])

        today = organisation_today()
        self.year = FinancialYear.objects.create(
            name=f"FY {today.year}", start_date=date(today.year, 1, 1), end_date=date(today.year, 12, 31),
        )
        self.centres = {}
        for code, department, school, owner in (
            ("SCI-A", self.science, self.school_a, self.holder_a),
            ("SCI-B", self.science, self.school_b, self.holder_b),
            ("SCI-C", self.science, self.school_c, self.holder_c),
            ("ART-B", self.arts, self.school_b, self.holder_b),
        ):
            centre = CostCenter.objects.create(
                name=code, code=code, department=department, campus=school.name, owner=owner,
            )
            BudgetAllocation.objects.create(cost_center=centre, financial_year=self.year, amount="1000000.00")
            self.centres[code] = centre

        self.budget_level = ApprovalLevel.objects.create(name="Budget review", role="Budget Holder", order=10)
        self.finance_level = ApprovalLevel.objects.create(name="Finance review", role="Finance", order=20)
        self.route = WorkflowRoute.objects.create(name="School route", code="SCHOOL", requisition_type="goods")
        WorkflowRouteStage.objects.create(route=self.route, name="Budget", order=1, approval_level=self.budget_level)
        WorkflowRouteStage.objects.create(route=self.route, name="Finance", order=2, approval_level=self.finance_level)
        self.item = CatalogueItem.objects.create(name="Beakers", type=CatalogueItem.ItemType.GOODS)

        self.req_a = self.submitted(self.school_a, self.science, "Alpha beakers")
        self.req_b = self.submitted(self.school_b, self.science, "Beta beakers")
        self.req_c = self.submitted(self.school_c, self.science, "Gamma beakers")
        self.art_a = self.submitted(self.school_a, self.arts, "Alpha paints")
        self.art_b = self.submitted(self.school_b, self.arts, "Beta paints")

    def submitted(self, school, department, title, *, amount="10.00", quantity=2):
        from .services import submit_requisition

        requisition = Requisition.objects.create(
            requester=self.requester, school=school, department=department, title=title,
            request_type=Requisition.RequestType.GOODS, workflow_route=self.route,
        )
        RequisitionItem.objects.create(
            requisition=requisition, catalogue_item=self.item, quantity=quantity,
            estimated_unit_cost=Decimal(amount),
        )
        submit_requisition(requisition)
        requisition.refresh_from_db()
        return requisition

    def as_user(self, user):
        self.client.force_authenticate(user)

    def ids(self, url, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.data)
        return {row["id"] for row in response.data["results"]}

    def recipients(self, requisition, event=NotificationEvent.APPROVAL_REQUEST):
        return set(Notification.objects.filter(
            related_type="requisitions.Requisition", related_id=str(requisition.pk), event=event,
        ).values_list("recipient__username", flat=True))


class BudgetHolderSchoolVisibilityTests(SchoolScopeSetup, APITestCase):
    def test_review_queue_lists_only_my_school_even_in_a_shared_department(self):
        self.as_user(self.holder_a)
        self.assertEqual(self.ids(f"{BASE}review/"), {self.req_a.pk})
        self.as_user(self.holder_b)
        self.assertEqual(self.ids(f"{BASE}review/"), {self.req_b.pk, self.art_b.pk})

    def test_shared_request_list_hides_other_schools(self):
        self.as_user(self.holder_b)
        listed = self.ids(BASE, page_size=50)
        self.assertNotIn(self.req_a.pk, listed)
        self.assertNotIn(self.art_a.pk, listed)
        self.assertNotIn(self.req_c.pk, listed)
        self.assertTrue({self.req_b.pk, self.art_b.pk} <= listed)

    def test_other_school_reads_return_404(self):
        self.as_user(self.holder_b)
        for requisition in (self.req_a, self.art_a, self.req_c):
            for url in (
                f"{BASE}review/{requisition.pk}/",
                f"{BASE}{requisition.pk}/",
                f"{BASE}{requisition.pk}/tracking/",
                f"{BASE}{requisition.pk}/approval-history/",
                f"{BASE}{requisition.pk}/attachments/999999/file/",
            ):
                with self.subTest(url=url):
                    self.assertEqual(self.client.get(url).status_code, 404)

    def test_own_school_detail_is_available(self):
        self.as_user(self.holder_a)
        response = self.client.get(f"{BASE}review/{self.req_a.pk}/")
        self.assertEqual(response.status_code, 200, response.data)

    def test_holder_of_two_schools_sees_both_and_only_those(self):
        School.objects.filter(pk=self.school_b.pk).update(owner=self.holder_a)
        CostCenter.objects.filter(code__in=["SCI-B", "ART-B"]).update(owner=self.holder_a)
        self.as_user(self.holder_a)
        self.assertEqual(
            self.ids(f"{BASE}review/"), {self.req_a.pk, self.req_b.pk, self.art_a.pk, self.art_b.pk},
        )
        self.assertEqual(self.client.get(f"{BASE}review/{self.req_c.pk}/").status_code, 404)

    def test_request_without_school_in_a_multi_school_department_belongs_to_nobody(self):
        unclear = self.submitted(self.school_a, self.science, "Unclear beakers")
        Requisition.objects.filter(pk=unclear.pk).update(school=None)
        for holder in (self.holder_a, self.holder_b, self.holder_c):
            self.as_user(holder)
            self.assertEqual(self.client.get(f"{BASE}review/{unclear.pk}/").status_code, 404)

    def test_request_without_school_in_a_single_school_department_uses_that_school(self):
        solo = Department.objects.create(name="Alpha Music", code="AMUS")
        solo.campuses.set([self.school_a])
        centre = CostCenter.objects.create(name="MUS-A", code="MUS-A", department=solo, owner=self.holder_a)
        BudgetAllocation.objects.create(cost_center=centre, financial_year=self.year, amount="500.00")
        request = self.submitted(self.school_a, solo, "Drums")
        Requisition.objects.filter(pk=request.pk).update(school=None)
        self.as_user(self.holder_a)
        self.assertIn(request.pk, self.ids(f"{BASE}review/"))
        self.as_user(self.holder_b)
        self.assertEqual(self.client.get(f"{BASE}review/{request.pk}/").status_code, 404)


class BudgetHolderSchoolActionTests(SchoolScopeSetup, APITestCase):
    def test_actions_on_another_school_request_return_404_and_change_nothing(self):
        self.as_user(self.holder_b)
        for requisition in (self.req_a, self.art_a):
            for action, payload in (
                ("approve", {}),
                ("return", {"reason": "Please correct the quantities."}),
                ("reject", {"reason": "This is not within budget."}),
                ("budget-exception", {"reason": "Needs an exception review."}),
            ):
                with self.subTest(requisition=requisition.title, action=action):
                    response = self.client.post(f"{BASE}{requisition.pk}/{action}/", payload, format="json")
                    self.assertEqual(response.status_code, 404, getattr(response, "data", None))
            requisition.refresh_from_db()
            self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
            self.assertEqual(requisition.current_level, self.budget_level)
            self.assertFalse(requisition.reviews.exists())

    def test_holder_can_approve_own_school_request(self):
        self.as_user(self.holder_a)
        response = self.client.post(f"{BASE}{self.req_a.pk}/approve/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.req_a.refresh_from_db()
        self.assertEqual(self.req_a.current_level, self.finance_level)


class BudgetHolderSchoolOrdersAndBudgetTests(SchoolScopeSetup, APITestCase):
    def order(self, requisition):
        Requisition.objects.filter(pk=requisition.pk).update(status=Requisition.Status.APPROVED)
        supplier, _ = Supplier.objects.get_or_create(
            name="Lab Supplies", defaults={"email": "lab@example.test", "status": "ACTIVE"},
        )
        return PurchaseOrder.objects.create(
            requisition=requisition, supplier=supplier, supplier_name="Lab Supplies", supplier_email="lab@example.test",
            requisition_title=requisition.title, department_name=requisition.department.name, lines=[],
            total="20.00", delivery_address="Store", terms="30 days", generated_by=self.finance,
            delivery_status=PurchaseOrder.DeliveryStatus.SENT, dispatched_at=timezone.now(),
            dispatched_by=self.finance,
        )

    def test_purchase_orders_are_school_scoped(self):
        mine, other = self.order(self.art_b), self.order(self.art_a)
        self.as_user(self.holder_b)
        self.assertEqual(self.ids("/api/budget-holder/purchase-orders/"), {mine.pk})
        self.assertEqual(self.client.get(f"/api/budget-holder/purchase-orders/{other.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"/api/budget-holder/purchase-orders/{mine.pk}/").status_code, 200)

    def test_budget_items_on_my_centre_for_another_school_are_hidden(self):
        category = CatalogueCategory.objects.create(name="Lab", code="LAB-2")
        item = CatalogueItem.objects.create(name="Tubes", code="ITM-TUBE", unit="pc", category_record=category)
        line = BudgetLine.objects.create(
            allocation=BudgetAllocation.objects.get(cost_center=self.centres["SCI-B"]), code="BL-T", name="Tubes", amount=20,
        )
        rows = {
            school.pk: BudgetItem.objects.create(
                line=line, school=school, catalogue_item=item, category=category,
                start_date=self.year.start_date, end_date=self.year.end_date, unit="pc",
                unit_cost=10, maximum_quantity=1, amount=10,
            ).pk
            for school in (self.school_a, self.school_b)
        }
        self.as_user(self.holder_b)
        self.assertEqual(self.ids("/api/budget-items/"), {rows[self.school_b.pk]})

    def test_overview_totals_exclude_other_schools(self):
        # Art B is 20.00 pending; Art A (School A) must not be counted for holder B.
        self.as_user(self.holder_b)
        response = self.client.get("/api/budget-holder/budget-overview/")
        self.assertEqual(response.status_code, 200, response.data)
        arts = next(row for row in response.data["departments"] if row["department"]["id"] == self.arts.pk)
        self.assertEqual(Decimal(arts["pending"]), Decimal("20.00"))
        science = next(row for row in response.data["departments"] if row["department"]["id"] == self.science.pk)
        self.assertEqual(Decimal(science["pending"]), Decimal("20.00"))
        self.assertEqual(Decimal(response.data["pending"]), Decimal("40.00"))
        self.assertEqual(Decimal(response.data["allocated"]), Decimal("2000000.00"))

    def test_department_budget_excludes_other_schools(self):
        self.as_user(self.holder_b)
        response = self.client.get(f"{BASE}budget/", {"department": self.arts.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Decimal(response.data["pending"]), Decimal("20.00"))

    def test_holder_departments_exclude_departments_of_other_schools_only(self):
        # Holder C holds no centre in Arts and heads no Arts school.
        self.as_user(self.holder_c)
        response = self.client.get("/api/budget-holder/budget-overview/")
        self.assertEqual([row["department"]["id"] for row in response.data["departments"]], [self.science.pk])

    def test_reports_and_exports_are_school_scoped(self):
        self.as_user(self.holder_b)
        for report_type in ("department_requests", "department_procurement", "department_spending"):
            with self.subTest(report_type=report_type):
                response = self.client.post(
                    "/api/reports/", {"report_type": report_type, "department": self.arts.pk}, format="json",
                )
                self.assertEqual(response.status_code, 201, response.data)
                text = str(response.data["results"])
                self.assertNotIn("Alpha paints", text)
                if report_type != "department_spending":
                    self.assertIn("Beta paints", text)
                export = self.client.get(f"/api/reports/{response.data['id']}/export/", {"export_format": "csv"})
                self.assertEqual(export.status_code, 200)
                self.assertNotIn(b"Alpha paints", b"".join(export.streaming_content) if export.streaming else export.content)
        spending = self.client.post(
            "/api/reports/", {"report_type": "department_spending", "department": self.arts.pk}, format="json",
        )
        pending = next(row for row in spending.data["results"] if row["name"] == "Pending")
        self.assertEqual(Decimal(pending["amount"]), Decimal("20.00"))


class BudgetHolderSchoolNotificationTests(SchoolScopeSetup, APITestCase):
    def test_approval_requests_go_only_to_the_request_school_head(self):
        self.assertEqual(self.recipients(self.req_a), {"head-a"})
        self.assertEqual(self.recipients(self.req_b), {"head-b"})
        self.assertEqual(self.recipients(self.req_c), {"head-c"})
        self.assertEqual(self.recipients(self.art_b), {"head-b"})
        # School A has no Arts cost centre, so nobody at another school is asked.
        self.assertNotIn("head-b", self.recipients(self.art_a))

    def test_overdue_alerts_go_only_to_the_request_school_head(self):
        process_finance_notifications(now=timezone.now() + timedelta(days=30))
        self.assertEqual(self.recipients(self.req_a, NotificationEvent.APPROVAL_OVERDUE), {"head-a"})
        self.assertEqual(self.recipients(self.req_b, NotificationEvent.APPROVAL_OVERDUE), {"head-b"})
        self.assertNotIn("head-b", self.recipients(self.art_a, NotificationEvent.APPROVAL_OVERDUE))

    def test_active_delegate_of_the_school_head_receives_instead(self):
        deputy = user_in("deputy-a")
        Delegation.objects.create(
            delegator=self.holder_a, delegate=deputy, start_date=organisation_today(),
            end_date=organisation_today() + timedelta(days=5),
        )
        request = self.submitted(self.school_a, self.science, "Delegated beakers")
        self.assertEqual(self.recipients(request), {"deputy-a"})

    def test_delegate_who_heads_another_school_still_covers_and_can_act(self):
        Delegation.objects.create(
            delegator=self.holder_a, delegate=self.holder_b, start_date=organisation_today(),
            end_date=organisation_today() + timedelta(days=5),
        )
        request = self.submitted(self.school_a, self.science, "Covered beakers")
        self.assertEqual(self.recipients(request), {"head-b"})
        self.as_user(self.holder_b)
        self.assertEqual(self.client.get(f"{BASE}review/{request.pk}/").status_code, 200)
        # The cover is for School A's head only; School C stays hidden.
        self.assertEqual(self.client.get(f"{BASE}review/{self.req_c.pk}/").status_code, 404)

    def test_escalation_to_budget_holder_role_stays_in_the_school(self):
        EscalationRule.objects.create(
            name="Budget SLA", approval_level=self.budget_level, escalate_after_hours=1,
            escalate_to_role="Budget Holder", transfer_approval=False, notify_delegator=False,
        )
        process_finance_notifications(now=timezone.now() + timedelta(days=3))
        self.assertEqual(self.recipients(self.req_a, NotificationEvent.APPROVAL_OVERDUE), {"head-a"})
        self.assertEqual(self.recipients(self.req_b, NotificationEvent.APPROVAL_OVERDUE), {"head-b"})

    def test_emergency_alert_reaches_only_the_request_school_head(self):
        Notification.objects.all().delete()
        notify_emergency_approvers(self.req_a, self.route)
        self.assertEqual(self.recipients(self.req_a), {"head-a", "school-finance"})

    def test_budget_usage_alert_goes_only_to_the_head_of_the_item_school(self):
        from configuration.budget_alerts import process_budget_alerts

        category = CatalogueCategory.objects.create(name="Lab", code="LAB-1")
        item = CatalogueItem.objects.create(name="Flasks", code="ITM-FLASK", unit="pc", category_record=category)
        allocation = BudgetAllocation.objects.get(cost_center=self.centres["SCI-B"])
        line = BudgetLine.objects.create(allocation=allocation, code="BL-LAB", name="Lab", amount=100)
        # A School A item placed on School B's centre: School B's head must not hear about it.
        for school in (self.school_a, self.school_b):
            budget = BudgetItem.objects.create(
                line=line, school=school, catalogue_item=item, category=category,
                start_date=self.year.start_date, end_date=self.year.end_date, unit="pc",
                unit_cost=10, maximum_quantity=1, amount=10,
            )
            request = Requisition.objects.create(
                requester=self.requester, school=school, department=self.science, title="Flasks",
                request_type="goods", status=Requisition.Status.APPROVED, submitted_at=timezone.now(),
            )
            row = RequisitionItem.objects.create(
                requisition=request, catalogue_item=item, quantity=1, estimated_unit_cost=Decimal("10.00"),
            )
            ItemBudgetReservation.objects.create(
                requisition=request, requisition_item=row, budget_item=budget,
                submission_at=request.submitted_at, amount=Decimal("10.00"), quantity=1,
            )
        Notification.objects.all().delete()
        process_budget_alerts()
        alerts = list(Notification.objects.filter(event=NotificationEvent.BUDGET_EXHAUSTION))
        self.assertTrue(alerts)
        self.assertEqual({alert.recipient for alert in alerts}, {self.holder_b})
        self.assertTrue(all("Alpha School" not in alert.message for alert in alerts))


class NoApprovalLimitTests(APITestCase):
    def test_unconfigured_limit_never_blocks_any_stage(self):
        for role in ("Department Head", "Budget Holder", "Finance"):
            level = ApprovalLevel.objects.create(name=role, role=role, order=ApprovalLevel.objects.count() + 1)
            with self.subTest(role=role):
                self.assertIsNone(level.approval_limit)
                self.assertIsNone(approval_limit_reason(level, Decimal("999999999.99")))

    def test_configured_limit_still_blocks(self):
        level = ApprovalLevel.objects.create(name="Capped", role="Budget Holder", order=1, approval_limit=Decimal("5.00"))
        self.assertIsNotNone(approval_limit_reason(level, Decimal("5.01")))


class NoApprovalLimitReviewTests(SchoolScopeSetup, APITestCase):
    def test_budget_holder_without_limit_has_approve_available(self):
        self.as_user(self.holder_a)
        response = self.client.get(f"{BASE}review/{self.req_a.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data["approval_blocked_reason"])

    def test_finance_without_limit_has_approve_available(self):
        self.as_user(self.holder_a)
        self.assertEqual(self.client.post(f"{BASE}{self.req_a.pk}/approve/", {}, format="json").status_code, 200)
        self.as_user(self.finance)
        self.client.post(f"{BASE}{self.req_a.pk}/finance-budget-validation/", format="json")
        response = self.client.get(f"{BASE}review/{self.req_a.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data["approval_blocked_reason"])

    def test_department_head_without_limit_has_approve_available(self):
        head = user_in("science-head")
        solo = Department.objects.create(name="Alpha Drama", code="ADRA", head=head)
        solo.campuses.set([self.school_a])
        # Department Head approval checks the department budget, so give it one.
        centre = CostCenter.objects.create(name="ADRA-A", code="ADRA-A", department=solo, campus=self.school_a.name)
        BudgetAllocation.objects.create(cost_center=centre, financial_year=self.year, amount="100000000.00")
        level = ApprovalLevel.objects.create(name="Head review", role="Department Head", order=5)
        route = WorkflowRoute.objects.create(
            name="Head route", code="HEAD", requisition_type="goods", requester_department=solo, selection_priority=1,
        )
        WorkflowRouteStage.objects.create(route=route, name="Head", order=1, approval_level=level)
        request = Requisition.objects.create(
            requester=self.requester, school=self.school_a, department=solo, title="Drama costumes",
            request_type=Requisition.RequestType.GOODS, workflow_route=route,
        )
        RequisitionItem.objects.create(
            requisition=request, catalogue_item=self.item, quantity=1, estimated_unit_cost=Decimal("90000000.00"),
        )
        from .services import submit_requisition
        submit_requisition(request)
        self.as_user(head)
        response = self.client.get(f"{BASE}review/{request.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data["approval_blocked_reason"])
