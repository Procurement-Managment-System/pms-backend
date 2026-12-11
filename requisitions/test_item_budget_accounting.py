from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.test import APIClient
from approvals.models import ApprovalLevel, Delegation
from approvals.routing import covered_assignments

from catalogue.models import CatalogueCategory, CatalogueItem
from configuration.budget_alerts import process_budget_alerts
from configuration.budget_item_views import BudgetItemListView
from configuration.models import BudgetAllocation, BudgetItem, BudgetLine, FinancialPeriod, FinancialYear, SystemSetting, WorkflowRoute, WorkflowRouteStage
from configuration.services import organisation_today
from departments.models import CostCenter, Department, DepartmentMembership, School
from notifications.models import Notification, NotificationEvent
from reports.models import ReportType
from reports.services import build_report_summary
from .budget import default_financial_year, department_budget, finance_budget_dashboard, request_budget, reserve_budget, validate_finance_budget
from .budget_ledger import allocate_payment, item_usage, apply_budget_prices
from .models import Requisition, RequisitionItem, RequisitionPayment
from .serializers import PaymentConfirmationSerializer, RequisitionSerializer
from .services import reject_requisition


class ItemBudgetAccountingTests(TestCase):
    def setUp(self):
        SystemSetting.objects.update_or_create(
            key="budget.alert_high_usage_percent",
            defaults={"label": "High budget usage threshold (%)", "value": "50", "value_type": "decimal"},
        )
        SystemSetting.objects.update_or_create(
            key="budget.alert_repeat_days",
            defaults={"label": "Budget alert repeat interval (days)", "value": "1", "value_type": "integer"},
        )
        self.user = get_user_model().objects.create_user(username="requester")
        self.holder = get_user_model().objects.create_user(username="holder")
        self.holder.groups.add(Group.objects.create(name="Budget Holder"))
        self.school = School.objects.create(name="Kibuli", code="KIB", owner=self.holder)
        self.department = Department.objects.create(name="Catering", code="CAT", campus="Kibuli")
        self.center = CostCenter.objects.create(name="Food", code="FOOD", department=self.department, owner=self.holder)
        today = organisation_today()
        self.year = FinancialYear.objects.create(name=str(today.year), start_date=date(today.year, 1, 1), end_date=date(today.year, 12, 31))
        self.allocation = BudgetAllocation.objects.create(cost_center=self.center, financial_year=self.year, amount=100)
        line = BudgetLine.objects.create(allocation=self.allocation, code="BL-1", name="Rice", amount=100)
        category = CatalogueCategory.objects.create(name="Food", code="CAT-1")
        self.item = CatalogueItem.objects.create(name="Rice", code="ITM-1", unit="kg", category_record=category)
        self.item.categories.add(category)
        self.budget = BudgetItem.objects.create(line=line, school=self.school, catalogue_item=self.item, category=category,
            start_date=self.year.start_date, end_date=self.year.end_date, unit="kg", unit_cost=10, maximum_quantity=10, amount=100)

    def request(self, amount="60.00", quantity=6):
        item = Requisition.objects.create(requester=self.user, department=self.department, school=self.school,
            title="Food", request_type="goods", status="SUBMITTED", submitted_at=timezone.now())
        RequisitionItem.objects.create(requisition=item, catalogue_item=self.item, quantity=quantity,
            estimated_unit_cost=Decimal(amount) / quantity)
        return item

    def pay(self, request, amount, reference="PAY-1", day=None):
        payment = RequisitionPayment.objects.create(requisition=request, supplier_name="Supplier", amount=Decimal(amount),
            payment_date=day or organisation_today(), payment_method="bank_transfer", transaction_reference=reference,
            evidence="payments/test.pdf", evidence_original_name="test.pdf", evidence_sha256="a" * 64, confirmed_by=self.holder)
        allocate_payment(payment, list(request.items.all()))
        return payment

    def test_request_list_identifies_requester_and_scoped_budget_line(self):
        from .serializers import RequisitionSerializer
        request = self.request()
        data = RequisitionSerializer(request).data
        self.assertEqual(data["requester_name"], "requester")
        self.assertEqual(data["cost_centre"], "Food")
        self.assertEqual(data["budget_line_name"], "Rice")
        self.assertEqual(data["category"], "Food")

    def test_matched_cost_centres_remain_visible_when_another_item_is_unmatched(self):
        from .serializers import RequisitionSerializer
        request = self.request()
        other = CatalogueItem.objects.create(name='Unbudgeted', code='ITM-OTHER', unit='kg')
        RequisitionItem.objects.create(requisition=request, catalogue_item=other, quantity=1, unit='kg')
        data = RequisitionSerializer(request).data
        self.assertEqual(data['cost_centre'], 'Food')
        self.assertEqual(data['budget_line_name'], 'Rice')

    def test_request_does_not_display_a_budget_from_another_school(self):
        from .serializers import RequisitionSerializer
        request = self.request()
        request.school = School.objects.create(name="Other", code="OTH")
        request.save(update_fields=["school"])
        data = RequisitionSerializer(request).data
        self.assertEqual(data["cost_centre"], "")
        self.assertEqual(data["budget_line_name"], "")

    def test_partial_payment_converts_hold_without_double_deduction(self):
        request = self.request()
        reserve_budget(request)
        request.status = "APPROVED"
        request.save()
        self.pay(request, "25.00")
        summary = department_budget(self.department, self.year)
        self.assertEqual((summary["spent"], summary["committed"], summary["available"]), (Decimal(25), Decimal(35), Decimal(40)))
        usage = item_usage(self.budget)
        self.assertEqual((usage["spent"], usage["reserved"], usage["available"]), (Decimal(25), Decimal(35), Decimal(40)))
        self.pay(request, "35.00", "PAY-2")
        self.assertEqual(item_usage(self.budget)["reserved"], Decimal(0))
        self.assertEqual(item_usage(self.budget)["available"], Decimal(40))

    def test_missing_request_prices_use_the_approved_budget_without_requester_estimates(self):
        request = self.request()
        request.items.update(estimated_unit_cost=None)
        self.assertEqual(apply_budget_prices(request), 1)
        row = request.items.get()
        self.assertEqual((row.estimated_unit_cost, row.unit), (Decimal(10), "kg"))
        self.assertEqual(apply_budget_prices(request), 0)
        reserve_budget(request)
        self.assertEqual(item_usage(self.budget)["reserved"], Decimal(60))

    def test_all_request_screens_get_the_same_scoped_budget_price_without_writing(self):
        request = self.request()
        request.items.update(estimated_unit_cost=None, unit='kg')
        data = RequisitionSerializer(request).data
        self.assertEqual(Decimal(data['items'][0]['estimated_unit_cost']), Decimal('10'))
        self.assertEqual(Decimal(data['estimated_total']), Decimal('60'))
        self.assertEqual(data['cost_centre'], 'Food')
        self.assertIsNone(request.items.get().estimated_unit_cost)

    def test_request_list_does_not_borrow_another_departments_budget(self):
        request = self.request()
        request.items.update(estimated_unit_cost=None)
        request.department = Department.objects.create(name='Other', code='OTHER', campus='Kibuli')
        request.save(update_fields=['department'])
        data = RequisitionSerializer(request).data
        self.assertIsNone(data['items'][0]['estimated_unit_cost'])
        self.assertIsNone(data['estimated_total'])
        self.assertEqual(data['cost_centre'], '')

    def test_request_list_does_not_price_a_mismatched_unit(self):
        request = self.request()
        request.items.update(estimated_unit_cost=None, unit='bag')
        data = RequisitionSerializer(request).data
        self.assertIsNone(data['items'][0]['estimated_unit_cost'])
        self.assertIsNone(data['estimated_total'])

    def test_request_budget_excludes_other_school_allocations_and_reservations(self):
        other_school = School.objects.create(name='Other campus', code='OTH')
        self.department.campuses.add(self.school, other_school)
        self.center.campus = self.school.name
        self.center.save(update_fields=['campus'])
        other_center = CostCenter.objects.create(name='Other food', code='FOOD-OTH',
            campus=other_school.name, department=self.department, owner=self.holder)
        BudgetAllocation.objects.create(cost_center=other_center, financial_year=self.year, amount=200)
        other_request = self.request()
        other_request.school = other_school
        other_request.budget_reserved_amount = Decimal('60.00')
        other_request.save(update_fields=['school', 'budget_reserved_amount'])
        request = self.request()
        budget = request_budget(request)
        self.assertEqual(budget['allocated'], Decimal('100'))
        self.assertEqual(budget['committed'], Decimal('0'))
        self.assertEqual(budget['available'], Decimal('100'))
        self.assertEqual(department_budget(self.department, self.year, school=other_school)['available'], Decimal('140'))
        dashboard = finance_budget_dashboard(year=self.year, campus=self.school)
        self.assertEqual(dashboard['summary']['allocated'], Decimal('100'))
        self.assertEqual(dashboard['summary']['committed'], Decimal('0'))
        other_dashboard = finance_budget_dashboard(year=self.year, campus=other_school)
        self.assertEqual(other_dashboard['summary']['allocated'], Decimal('200'))
        self.assertEqual(other_dashboard['summary']['committed'], Decimal('60'))
        head = get_user_model().objects.create_user(username='school-head')
        head.groups.add(Group.objects.create(name='Department Head'))
        self.department.head = head
        self.department.save(update_fields=['head'])
        DepartmentMembership.objects.create(user=head, department=self.department, school=self.school, is_primary=True)
        client = APIClient()
        client.force_authenticate(head)
        response = client.get('/api/requisitions/budget/', {'financial_year': self.year.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Decimal(response.data['allocated']), Decimal('100'))

    def test_unassigned_cost_centre_is_not_assumed_to_belong_to_one_of_multiple_schools(self):
        other_school = School.objects.create(name='Other campus', code='OTH')
        self.department.campuses.add(self.school, other_school)
        budget = department_budget(self.department, self.year, school=self.school)
        self.assertFalse(budget['has_budget'])
        self.assertEqual(budget['allocated'], Decimal('0'))

    def test_review_uses_scoped_budget_for_old_unpriced_request(self):
        from .serializers import RequisitionReviewDetailSerializer
        request = self.request()
        request.items.update(estimated_unit_cost=None)
        data = RequisitionReviewDetailSerializer(request).data
        self.assertEqual(Decimal(data['estimated_total']), Decimal('60'))
        self.assertEqual(Decimal(data['items'][0]['estimated_unit_cost']), Decimal('10'))
        details = data['items'][0]['budget_details']
        self.assertEqual(Decimal(data['department_budget']['request_total']), Decimal('60'))
        self.assertEqual(Decimal(data['department_budget']['available_after_request']), Decimal('40'))
        self.assertEqual(Decimal(details['allocated']), Decimal('100'))
        self.assertEqual(Decimal(details['projected_remaining']), Decimal('40'))
        self.assertIsNone(request.items.get().estimated_unit_cost)

    def test_review_does_not_use_another_schools_budget(self):
        from .serializers import RequisitionReviewDetailSerializer
        request = self.request()
        request.items.update(estimated_unit_cost=None)
        request.school = School.objects.create(name='Other school', code='OTHER')
        request.save(update_fields=['school'])
        data = RequisitionReviewDetailSerializer(request).data
        self.assertIsNone(data['estimated_total'])
        self.assertIsNone(data['items'][0]['budget_details'])
        self.assertIsNone(data['department_budget']['request_total'])
        self.assertIsNone(data['department_budget']['available_after_request'])

    def test_holder_review_blocks_approval_when_item_unit_does_not_match(self):
        level = ApprovalLevel.objects.create(name="Budget", role="Budget Holder", order=1)
        route = WorkflowRoute.objects.create(name="Budget review", code="BUD-REVIEW", requisition_type="goods")
        WorkflowRouteStage.objects.create(route=route, name="Budget", order=1, approval_level=level)
        requisition = self.request()
        requisition.current_level = level
        requisition.workflow_route = route
        requisition.save(update_fields=["current_level", "workflow_route"])
        requisition.items.update(unit="sack")

        client = APIClient()
        client.force_authenticate(self.holder)
        response = client.get(f"/api/requisitions/review/{requisition.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("unit changed", response.data["department_budget"]["item_budget_issue"])
        self.assertFalse(response.data["can_approve"])
        self.assertTrue(response.data["can_return"])
        self.assertEqual(client.post(f"/api/requisitions/{requisition.pk}/approve/").status_code, 400)
        self.assertFalse(requisition.item_budget_reservations.exists())

    def test_department_head_passes_over_budget_request_to_budget_holder(self):
        head = get_user_model().objects.create_user(username='department-head')
        head.groups.add(Group.objects.create(name='Department Head'))
        self.department.head = head
        self.department.save(update_fields=['head'])
        level = ApprovalLevel.objects.create(name='Department', role='Department Head', order=1)
        route = WorkflowRoute.objects.create(name='Department review', code='HEAD-REVIEW', requisition_type='goods')
        WorkflowRouteStage.objects.create(route=route, name='Department', order=1, approval_level=level)
        requisition = self.request(amount='55', quantity=11)
        requisition.current_level = level
        requisition.workflow_route = route
        requisition.save(update_fields=['current_level', 'workflow_route'])
        client = APIClient()
        client.force_authenticate(head)
        detail = client.get(f'/api/requisitions/review/{requisition.pk}/')
        self.assertEqual(detail.status_code, 200, detail.data)
        # The Department Head still sees that the request is over budget...
        self.assertIn('out of budget', detail.data['department_budget']['item_budget_issue'].lower())
        # ...but may approve it: the Budget Holder decides on the budget exception.
        self.assertTrue(detail.data['can_approve'])
        self.assertIsNone(detail.data['approval_blocked_reason'])
        self.assertEqual(client.post(f'/api/requisitions/{requisition.pk}/approve/').status_code, 200)
        # Nothing is reserved at the Department Head stage.
        self.assertFalse(requisition.item_budget_reservations.exists())

    def test_tracking_reports_the_recorded_return_stage(self):
        from audit.models import AuditLog
        from .serializers import RequisitionTrackingSerializer

        requisition = self.request()
        requisition.status = Requisition.Status.RETURNED_FOR_REVISION
        requisition.save(update_fields=['status'])
        AuditLog.objects.create(module='requisitions', object_type='requisitions.Requisition',
            object_id=str(requisition.pk), action=AuditLog.Action.RETURN,
            changes={'decision_level': {'from': None, 'to': 42}})
        self.assertEqual(RequisitionTrackingSerializer(requisition).data['returned_level'], 42)

    def test_holder_review_distinguishes_department_balance_from_item_quantity(self):
        level = ApprovalLevel.objects.create(name="Budget", role="Budget Holder", order=1)
        route = WorkflowRoute.objects.create(name="Item budget review", code="ITEM-REVIEW", requisition_type="goods")
        WorkflowRouteStage.objects.create(route=route, name="Budget", order=1, approval_level=level)
        requisition = self.request(amount="55.00", quantity=11)
        requisition.current_level = level
        requisition.workflow_route = route
        requisition.save(update_fields=["current_level", "workflow_route"])

        client = APIClient()
        client.force_authenticate(self.holder)
        response = client.get(f"/api/requisitions/review/{requisition.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        budget = response.data["department_budget"]
        self.assertEqual(Decimal(budget["available_after_request"]), Decimal("45"))
        self.assertFalse(response.data["can_approve"])
        self.assertTrue(budget["requires_exception"])
        self.assertIn('exceeds', response.data['items'][0]['budget_details']['issue'])
        self.assertIn("Available quantity: 10", response.data["approval_blocked_reason"])
        self.assertIn("requested quantity: 11", response.data["approval_blocked_reason"])

        requisition.items.update(quantity=5, estimated_unit_cost=Decimal("10"))
        response = client.get(f"/api/requisitions/review/{requisition.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["can_approve"])
        self.assertEqual(response.data['items'][0]['budget_details']['issue'], '')
        self.assertFalse(response.data["department_budget"]["requires_exception"])
        self.assertIsNone(response.data["approval_blocked_reason"])

    def test_unmatched_item_explains_that_no_item_budget_matches(self):
        requisition = self.request()
        other = CatalogueItem.objects.create(name="Other item", code="ITM-OTHER", unit="kg")
        requisition.items.update(catalogue_item=other)
        budget = request_budget(requisition)
        self.assertGreater(budget["available_after_request"], 0)
        self.assertTrue(budget["requires_exception"])
        self.assertIn("no approved item budget matches this school and date", budget["item_budget_issue"])

    def test_other_cost_centre_holder_cannot_see_request_or_attachments(self):
        intruder = get_user_model().objects.create_user(username="other-holder")
        intruder.groups.add(self.holder.groups.get())
        CostCenter.objects.create(
            name="Other", code="FOOD-OTHER", department=self.department, owner=intruder,
        )
        level = ApprovalLevel.objects.create(name="Budget", role="Budget Holder", order=1)
        route = WorkflowRoute.objects.create(name="Budget review", code="BUD-REVIEW", requisition_type="goods")
        WorkflowRouteStage.objects.create(route=route, name="Budget", order=1, approval_level=level)
        requisition = self.request()
        requisition.current_level = level
        requisition.workflow_route = route
        requisition.save(update_fields=["current_level", "workflow_route"])
        attachment = requisition.attachments.create(
            file="private/budget.pdf", original_name="budget.pdf",
        )
        from .services import alert_approvers

        alert_approvers(level, requisition)
        self.assertTrue(Notification.objects.filter(recipient=self.holder, title="Approver action required").exists())
        self.assertFalse(Notification.objects.filter(recipient=intruder, title="Approver action required").exists())

        client = APIClient()
        client.force_authenticate(intruder)
        for url in ("/api/requisitions/", "/api/requisitions/review/"):
            self.assertEqual(client.get(url).data["results"], [])
        for suffix in ("", "tracking/", f"attachments/{attachment.pk}/file/", f"attachments/{attachment.pk}/download/"):
            self.assertEqual(client.get(f"/api/requisitions/{requisition.pk}/{suffix}").status_code, 404)
        response = client.get(f"/api/requisitions/review/{requisition.pk}/")
        self.assertIn(response.status_code, (403, 404))
        response = client.post(
            f"/api/requisitions/{requisition.pk}/return/", {"reason": "Review the item quantities."},
        )
        self.assertEqual(response.status_code, 404)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

        client.force_authenticate(self.holder)
        response = client.get(f"/api/requisitions/review/{requisition.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["attachments"][0]["original_name"], "budget.pdf")

    def test_review_does_not_deduct_existing_reservation_twice(self):
        from .serializers import RequisitionReviewDetailSerializer
        request = self.request()
        reserve_budget(request)
        details = RequisitionReviewDetailSerializer(request).data['items'][0]['budget_details']
        self.assertEqual(Decimal(details['reserved']), Decimal('60'))
        self.assertEqual(Decimal(details['projected_remaining']), Decimal('40'))

    def test_submission_prices_from_budget_before_entering_the_approval_queue(self):
        from .services import submit_requisition
        level = ApprovalLevel.objects.create(name="Budget review", role="Budget Holder", order=1)
        route = WorkflowRoute.objects.create(name="Standard", code="STANDARD", requisition_type="goods")
        WorkflowRouteStage.objects.create(route=route, name="Budget review", order=1, approval_level=level)
        request = self.request()
        request.status, request.submitted_at = "DRAFT", None
        request.save()
        request.items.update(estimated_unit_cost=None)
        submit_requisition(request)
        request.refresh_from_db()
        self.assertEqual(request.status, "SUBMITTED")
        self.assertEqual(request.items.get().estimated_unit_cost, Decimal(10))
        self.assertTrue(Notification.objects.filter(recipient=self.holder).exists())
        self.assertIsNone(request.budget_reserved_amount)
        self.assertFalse(request.item_budget_reservations.exists())

    def test_priced_lines_are_not_overwritten_and_wrong_school_does_not_get_prices(self):
        request = self.request("30.00", 6)
        self.assertEqual(apply_budget_prices(request), 0)
        self.assertEqual(request.items.get().estimated_unit_cost, Decimal(5))
        request.items.update(estimated_unit_cost=None)
        request.school = School.objects.create(name="Buwaate", code="BUW")
        request.save()
        self.assertEqual(apply_budget_prices(request), 0)
        self.assertIsNone(request.items.get().estimated_unit_cost)

    def test_quantity_limits_do_not_mix_different_units(self):
        request = self.request()
        request.items.update(unit="bag")
        with self.assertRaises(ValidationError):
            reserve_budget(request)

    def test_later_request_cannot_use_reserved_funds(self):
        reserve_budget(self.request())
        with self.assertRaises(ValidationError):
            reserve_budget(self.request("50.00", 5))
        self.assertEqual(self.budget.reservations.count(), 1)

    def test_quantity_ceiling_applies_even_with_low_price(self):
        with self.assertRaises(ValidationError):
            reserve_budget(self.request("11.00", 11))
        self.assertFalse(self.budget.reservations.exists())

    def test_rejection_releases_hold(self):
        request = self.request()
        reserve_budget(request)
        reject_requisition(request, "No longer needed")
        self.assertEqual(item_usage(self.budget)["available"], Decimal(100))
        self.assertIsNotNone(self.budget.reservations.get().released_at)

    def test_verification_without_payment_keeps_money_reserved(self):
        request = self.request()
        reserve_budget(request)
        request.status = "VERIFIED"
        request.save()
        self.assertEqual(department_budget(self.department, self.year)["spent"], Decimal(0))
        self.assertEqual(item_usage(self.budget)["reserved"], Decimal(60))

    def test_daily_alert_and_immediate_exhaustion_alert(self):
        reserve_budget(self.request())
        self.assertEqual(process_budget_alerts(), 1)
        self.assertEqual(process_budget_alerts(), 0)
        reserve_budget(self.request("40.00", 4))
        self.assertEqual(process_budget_alerts(), 1)
        self.assertEqual(Notification.objects.filter(title="Out of budget", recipient=self.holder).count(), 1)
        self.assertEqual(item_usage(self.budget)["status"], "out_of_budget")

    def test_budget_alerts_use_the_budget_exhaustion_event(self):
        reserve_budget(self.request())
        self.assertEqual(process_budget_alerts(), 1)
        reserve_budget(self.request("40.00", 4))
        self.assertEqual(process_budget_alerts(), 1)
        notices = Notification.objects.filter(recipient=self.holder, related_type="configuration.BudgetItem")
        self.assertEqual(
            sorted(notices.values_list("title", "event")),
            [("High budget usage", NotificationEvent.BUDGET_EXHAUSTION),
             ("Out of budget", NotificationEvent.BUDGET_EXHAUSTION)],
        )

    def test_admin_usage_threshold_controls_the_alert(self):
        reserve_budget(self.request())
        setting = SystemSetting.objects.get(key="budget.alert_high_usage_percent")
        setting.value = "75"
        setting.save(update_fields=["value"])
        self.assertEqual(item_usage(self.budget)["status"], "normal")
        self.assertEqual(process_budget_alerts(), 0)

        setting.value = "55"
        setting.save(update_fields=["value"])
        self.assertEqual(item_usage(self.budget)["status"], "high_usage")
        self.assertEqual(process_budget_alerts(), 1)
        self.assertEqual(process_budget_alerts(), 0)
        self.assertTrue(Notification.objects.filter(recipient=self.holder, title="High budget usage").exists())

    def test_exactly_half_is_not_high_usage(self):
        reserve_budget(self.request("50.00", 5))
        self.assertEqual(item_usage(self.budget)["status"], "normal")
        self.assertEqual(process_budget_alerts(), 0)

    def test_holder_refers_without_returning_and_finance_restarts_exception_review(self):
        budget_level = ApprovalLevel.objects.create(name="Budget", role="Budget Holder", order=1)
        finance_level = ApprovalLevel.objects.create(name="Finance", role="Finance", order=2)
        finance = get_user_model().objects.create_user(username="finance")
        finance.groups.add(Group.objects.create(name="Finance"))
        normal = WorkflowRoute.objects.create(name="Normal", code="NORMAL", requisition_type="goods")
        exceptional = WorkflowRoute.objects.create(name="Exception", code="EXCEPTION", requisition_type="goods", is_exception_path=True)
        for route in (normal, exceptional):
            WorkflowRouteStage.objects.create(route=route, name="Budget", order=1, approval_level=budget_level)
            WorkflowRouteStage.objects.create(route=route, name="Finance", order=2, approval_level=finance_level)
        item = self.request("110.00", 11)
        item.workflow_route, item.current_level = normal, budget_level
        item.save()
        original_submission = item.submitted_at
        client = APIClient()
        client.force_authenticate(self.holder)
        response = client.post(f"/api/requisitions/{item.pk}/budget-exception/", {"reason": "Additional food is required."}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        item.refresh_from_db()
        self.assertEqual(item.status, "SUBMITTED")
        self.assertIsNotNone(item.budget_exception_requested_at)
        client.force_authenticate(finance)
        response = client.post(f"/api/requisitions/{item.pk}/authorize-exception/", {"workflow_route": exceptional.pk,
            "reason": "Review additional food funding."}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        item.refresh_from_db()
        self.assertGreater(item.submitted_at, original_submission)
        self.assertEqual(item.workflow_route_id, exceptional.pk)
        self.assertIsNone(item.budget_exception_requested_at)
        # Exception routing never grants funds that have not been allocated.
        with self.assertRaises(ValidationError):
            reserve_budget(item)

    def test_holder_can_refer_a_request_above_their_configured_approval_limit(self):
        budget_level = ApprovalLevel.objects.create(
            name="Budget", role="Budget Holder", order=1, approval_limit=Decimal("40.00"),
        )
        finance = get_user_model().objects.create_user(username="finance")
        finance.groups.add(Group.objects.create(name="Finance"))
        route = WorkflowRoute.objects.create(name="Budget review", code="BUD-REVIEW", requisition_type="goods")
        WorkflowRouteStage.objects.create(route=route, name="Budget", order=1, approval_level=budget_level)
        requisition = self.request()
        requisition.current_level = budget_level
        requisition.workflow_route = route
        requisition.save(update_fields=["current_level", "workflow_route"])

        client = APIClient()
        client.force_authenticate(self.holder)
        response = client.post(
            f"/api/requisitions/{requisition.pk}/budget-exception/",
            {"reason": "The amount exceeds my approval authority."}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        self.assertIsNotNone(requisition.budget_exception_requested_at)
        self.assertIsNone(requisition.budget_reserved_amount)
        self.assertTrue(Notification.objects.filter(recipient=finance, title="Budget exception review").exists())

    def test_holder_report_totals_and_requests_use_owned_budget_lines(self):
        outside = CostCenter.objects.create(name="Outside", code="OUT-REPORT", department=self.department)
        BudgetAllocation.objects.create(cost_center=outside, financial_year=self.year, amount="900.00")
        request = self.request()
        reserve_budget(request)
        request.status = Requisition.Status.APPROVED
        request.save(update_fields=["status"])
        self.pay(request, "25.00")
        unattributed = self.request()
        unattributed.items.update(catalogue_item=None, custom_name="Unattributed purchase")

        client = APIClient()
        client.force_authenticate(self.holder)
        spending = client.post(
            "/api/reports/", {"report_type": "department_spending", "financial_year": self.year.pk}, format="json",
        )
        self.assertEqual(spending.status_code, 201, spending.data)
        rows = {row["name"]: row["amount"] for row in spending.data["results"] if row["record_type"] == "summary"}
        self.assertEqual(rows["Allocated"], "100.00")
        self.assertEqual(rows["Committed"], "35.00")
        self.assertEqual(rows["Spent"], "25.00")
        self.assertEqual(rows["Available"], "40.00")

        listing = client.post("/api/reports/", {"report_type": "department_requests"}, format="json")
        self.assertEqual(listing.status_code, 201, listing.data)
        self.assertEqual([row["id"] for row in listing.data["results"]], [request.pk])
        report_url = f'/api/reports/{spending.data["id"]}/'
        self.assertEqual(client.get(report_url).status_code, 200)
        self.center.is_active = False
        self.center.save(update_fields=["is_active"])
        self.assertEqual(client.get(report_url).status_code, 404)

    def test_rolling_totals_use_payment_date(self):
        request = self.request()
        reserve_budget(request)
        request.status = "APPROVED"
        request.save()
        self.pay(request, "20.00", day=organisation_today() - timedelta(days=130))
        self.pay(request, "40.00", "PAY-2")
        api_request = APIRequestFactory().get("/api/budget-items/")
        force_authenticate(api_request, self.holder)
        response = BudgetItemListView.as_view()(api_request)
        row = response.data["results"][0]
        self.assertIsInstance(row["spent_3_months"], str)
        self.assertEqual(Decimal(row["spent_3_months"]), Decimal(40))
        self.assertEqual(Decimal(row["spent_6_months"]), Decimal(60))
        self.assertEqual(Decimal(row["spent_12_months"]), Decimal(60))

    def test_payment_rounding_never_changes_total(self):
        request = self.request("0.03", 1)
        RequisitionItem.objects.create(requisition=request, catalogue_item=self.item, quantity=1, estimated_unit_cost="0.02")
        first = self.pay(request, "0.01")
        second = self.pay(request, "0.04", "PAY-2")
        self.assertEqual(sum((row.amount for row in first.item_allocations.all()), Decimal(0)), Decimal("0.01"))
        self.assertEqual(sum((row.amount for row in second.item_allocations.all()), Decimal(0)), Decimal("0.04"))
        for item in request.items.all():
            self.assertEqual(sum((row.amount for row in item.payment_allocations.all()), Decimal(0)), item.estimated_unit_cost)


    def test_finance_business_dates_use_kampala_at_utc_rollovers(self):
        instants = (
            (datetime(2026, 11, 21, 21, 30, tzinfo=UTC), date(2026, 11, 22)),
            (datetime(2026, 11, 22, 0, 30, tzinfo=UTC), date(2026, 11, 22)),
            (datetime(2026, 12, 31, 22, 0, tzinfo=UTC), date(2027, 1, 1)),
            (datetime(2027, 6, 30, 23, 30, tzinfo=UTC), date(2027, 7, 1)),
        )
        for instant, day in instants:
            with self.subTest(instant=instant), transaction.atomic(), patch(
                "django.utils.timezone.now", return_value=instant
            ):
                previous_day = day - timedelta(days=1)
                FinancialYear.objects.filter(pk=self.year.pk).update(
                    start_date=previous_day - timedelta(days=365), end_date=previous_day,
                )
                self.assertEqual(default_financial_year().pk, self.year.pk)
                year = FinancialYear.objects.create(
                    name="Current local year", start_date=day, end_date=day + timedelta(days=364),
                )
                BudgetAllocation.objects.filter(pk=self.allocation.pk).update(financial_year=year)
                BudgetItem.objects.filter(pk=self.budget.pk).update(start_date=day, end_date=day)
                period = FinancialPeriod(
                    start_date=day, end_date=day + timedelta(days=1),
                )
                self.assertEqual(period.status, "active")
                Delegation.objects.create(
                    delegator=self.holder, delegate=self.user, start_date=day, end_date=day,
                )
                self.assertEqual(covered_assignments([self.holder])[0][1], self.user)
                self.assertEqual(covered_assignments([self.holder], now=instant)[0][1], self.user)
                self.assertEqual(organisation_today(), day)
                self.assertEqual(default_financial_year(), year)

                serializer = PaymentConfirmationSerializer()
                self.assertEqual(serializer.validate_payment_date(day), day)
                with self.assertRaises(ValidationError):
                    serializer.validate_payment_date(day + timedelta(days=1))

                request = self.request("90.00", 9)
                self.assertEqual(RequisitionSerializer(request).data["budget_line_name"], "Rice")
                self.assertEqual(request_budget(request)["financial_year"]["id"], year.pk)
                request.items.update(estimated_unit_cost=None)
                self.assertEqual(apply_budget_prices(request), 1)
                validation, _ = validate_finance_budget(request, self.holder)
                self.assertTrue(validation.is_sufficient)
                self.assertEqual(validation.financial_year, year)
                self.assertEqual(request.item_budget_reservations.get().budget_item_id, self.budget.pk)

                dashboard = finance_budget_dashboard(year=year)
                self.assertEqual(dashboard["summary"]["committed"], Decimal(90))
                self.assertEqual(dashboard["monthly_spend"][0]["month"], day.strftime("%b %Y"))
                self.assertTrue(next(value for value in dashboard["financial_years"] if value["id"] == year.pk)["is_current"])
                for report_day, expected in ((day, 1), (previous_day, 0)):
                    summary = build_report_summary(
                        ReportType.FINANCE_BUDGET_VALIDATIONS,
                        {"date_from": report_day, "date_to": report_day},
                    )
                    self.assertEqual(summary["total_validations"], expected)

                self.assertEqual(process_budget_alerts(), 1)
                self.pay(request, "10.00", day=day)
                api_request = APIRequestFactory().get("/api/budget-items/")
                force_authenticate(api_request, self.holder)
                response = BudgetItemListView.as_view()(api_request)
                self.assertEqual(Decimal(response.data["results"][0]["spent_3_months"]), Decimal(10))
                with patch("django.utils.timezone.now", return_value=instant + timedelta(days=1)):
                    self.assertEqual(process_budget_alerts(), 0)
                transaction.set_rollback(True)
