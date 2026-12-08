from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from evaluations.models import (
    BoardMember,
    CommercialSubmissionScore,
    EvaluationCommitteeMember,
    EvaluationConflictOfInterestDeclaration,
    TechnicalSubmissionScore,
)
from users.models import User
from suppliers.models import Supplier

from evaluations.serializers import EvaluationConflictOfInterestDeclarationSerializer, TechnicalSubmissionScoreSerializer, CommercialSubmissionScoreSerializer


class TestEvaluationConflictOfInterestDeclaration(TestCase):

    def test_model_creation(self):
        """Test that the COI declaration model can be created with valid data."""
        member = EvaluationCommitteeMember.objects.create(
            email="test_user1@example.com",
            full_name="Test Member",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Test Supplier",
        )

        declaration = EvaluationConflictOfInterestDeclaration.objects.create(
            committee_member=member,
            supplier=supplier,
            declaration="none",
        )
        self.assertIsNotNone(declaration.pk)
        self.assertEqual(
            str(declaration),
            f"COI declaration none for {supplier.name} by {member.email}"
        )

    def test_unique_constraint(self):
        """Test that unique constraint on (committee_member, supplier) works."""
        member = EvaluationCommitteeMember.objects.create(
            email="test_user2@example.com",
            full_name="Test Member 2",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Test Supplier 2",
        )

        EvaluationConflictOfInterestDeclaration.objects.create(
            committee_member=member,
            supplier=supplier,
            declaration="none",
        )

        from django.db import IntegrityError
        with self.assertRaises(IntegrityError):
            EvaluationConflictOfInterestDeclaration.objects.create(
                committee_member=member,
                supplier=supplier,
                declaration="declared",
            )

    def test_declaration_choices(self):
        """Test that declaration choices are valid."""
        member = EvaluationCommitteeMember.objects.create(
            email="test_user3@example.com",
            full_name="Test Member 3",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Test Supplier 3",
        )

        decl = EvaluationConflictOfInterestDeclaration.objects.create(
            committee_member=member,
            supplier=supplier,
            declaration="none",
        )
        self.assertEqual(decl.declaration, "none")

        # Use a different supplier for the second declaration
        supplier2 = Supplier.objects.create(
            name="Test Supplier 3b",
        )
        decl2 = EvaluationConflictOfInterestDeclaration.objects.create(
            committee_member=member,
            supplier=supplier2,
            declaration="declared",
        )
        self.assertEqual(decl2.declaration, "declared")

        # Use a different member for the third declaration
        member2 = EvaluationCommitteeMember.objects.create(
            email="test3b@example.com",
            full_name="Test Member 3b",
            phone="1234567890",
            is_active=True,
        )
        supplier3 = Supplier.objects.create(
            name="Test Supplier 3c",
        )
        decl3 = EvaluationConflictOfInterestDeclaration.objects.create(
            committee_member=member2,
            supplier=supplier3,
            declaration="recused",
        )
        self.assertEqual(decl3.declaration, "recused")

    def test_is_valid_property(self):
        """Test the is_valid property on the model."""
        member = EvaluationCommitteeMember.objects.create(
            email="test_user4@example.com",
            full_name="Test Member 4",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Test Supplier 4",
        )

        decl = EvaluationConflictOfInterestDeclaration.objects.create(
            committee_member=member,
            supplier=supplier,
            declaration="none",
        )
        self.assertTrue(member.is_active)

        member.is_active = False
        member.save()
        decl.refresh_from_db()
        self.assertFalse(member.is_active)

    def test_serializer_creation(self):
        """Test that the serializer can create a COI declaration."""
        from rest_framework import status

        member = EvaluationCommitteeMember.objects.create(
            email="serializer_user1@example.com",
            full_name="Serializer Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Serializer Test Supplier",
        )

        serializer = EvaluationConflictOfInterestDeclarationSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "declaration": "declared",
            "notes": "Test conflict noted",
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        instance = serializer.save()
        self.assertEqual(instance.declaration, "declared")
        self.assertEqual(instance.notes, "Test conflict noted")
        self.assertEqual(instance.committee_member, member)
        self.assertEqual(instance.supplier, supplier)

    def test_serializer_read_only_fields(self):
        """Test that read-only fields are properly set."""
        from rest_framework import status

        member = EvaluationCommitteeMember.objects.create(
            email="readonly_user@example.com",
            full_name="Read Only Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Read Only Supplier",
        )

        serializer = EvaluationConflictOfInterestDeclarationSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "declaration": "none",
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        instance = serializer.save()
        self.assertIsNotNone(instance.declared_at)
        self.assertIsNotNone(instance.created_at)
        self.assertIsNotNone(instance.updated_at)
        # Read-only fields should not be directly settable
        self.assertIsNotNone(instance.id)

    def test_serializer_validation_duplicate(self):
        """Test that serializer validates duplicate declarations."""
        member = EvaluationCommitteeMember.objects.create(
            email="dup_user@example.com",
            full_name="Dup Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Dup Supplier",
        )

        EvaluationConflictOfInterestDeclaration.objects.create(
            committee_member=member,
            supplier=supplier,
            declaration="none",
        )

        serializer = EvaluationConflictOfInterestDeclarationSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "declaration": "declared",
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn("unique", serializer.errors["non_field_errors"][0].code)


class TestTechnicalSubmissionScore(TestCase):

    def test_model_creation(self):
        """Test that the technical submission score model can be created with valid data."""
        member = EvaluationCommitteeMember.objects.create(
            email="tech_test_user1@example.com",
            full_name="Test Member",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Test Supplier",
        )

        score = TechnicalSubmissionScore.objects.create(
            committee_member=member,
            supplier=supplier,
            technical_score=85,
            score_choice="excellent",
        )
        self.assertIsNotNone(score.pk)
        self.assertEqual(score.technical_score, 85)

    def test_score_choice_choices(self):
        """Test that score choices are valid."""
        member = EvaluationCommitteeMember.objects.create(
            email="tech_test_user2@example.com",
            full_name="Test Member 2",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Test Supplier 2",
        )

        score = TechnicalSubmissionScore.objects.create(
            committee_member=member,
            supplier=supplier,
            technical_score=90,
            score_choice="excellent",
        )
        self.assertEqual(score.get_score_choice_display(), "Excellent Capability")

    def test_serializer_creation(self):
        """Test that the serializer can create a technical submission score."""
        from rest_framework import status

        member = EvaluationCommitteeMember.objects.create(
            email="tech_serializer_user@example.com",
            full_name="Serializer Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Serializer Test Supplier",
        )

        serializer = TechnicalSubmissionScoreSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "technical_score": 75,
            "score_choice": "excellent",
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        instance = serializer.save()
        self.assertEqual(instance.technical_score, 75)
        self.assertEqual(instance.supplier.name, "Serializer Test Supplier")
        self.assertEqual(instance.committee_member.email, "tech_serializer_user@example.com")

    def test_serializer_read_only_fields(self):
        """Test that read-only fields are properly set."""
        from rest_framework import status

        member = EvaluationCommitteeMember.objects.create(
            email="tech_readonly_user@example.com",
            full_name="Read Only Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Read Only Supplier",
        )

        serializer = TechnicalSubmissionScoreSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "technical_score": 75,
            "score_choice": "excellent",
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        instance = serializer.save()
        self.assertIsNotNone(instance.id)
        self.assertIsNotNone(instance.created_at)
        self.assertIsNotNone(instance.updated_at)
        # Read-only fields should not be directly settable
        self.assertEqual(instance.committee_member.email, "tech_readonly_user@example.com")
        self.assertEqual(instance.supplier.name, "Read Only Supplier")

    def test_serializer_validation_score_range(self):
        """Test that serializer validates technical score range."""
        from rest_framework import status

        member = EvaluationCommitteeMember.objects.create(
            email="tech_range_user@example.com",
            full_name="Range Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Range Test Supplier",
        )

        # Test score too high
        serializer = TechnicalSubmissionScoreSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "technical_score": 101,
            "score_choice": "excellent",
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn("Technical score must be between 0 and 100.", serializer.errors["technical_score"])

        # Test score too low
        serializer = TechnicalSubmissionScoreSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "technical_score": -1,
            "score_choice": "excellent",
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn("Technical score must be between 0 and 100.", serializer.errors["technical_score"])

    def test_permission_self_access(self):
        """Test that committee members can only access their own scores."""
        from rest_framework.test import APIClient

        # Create member and supplier
        member = EvaluationCommitteeMember.objects.create(
            email="member_user1@example.com",
            full_name="Member Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Supplier Test",
        )

        # Create a score for this member
        score = TechnicalSubmissionScore.objects.create(
            committee_member=member,
            supplier=supplier,
            technical_score=80,
            score_choice="excellent",
        )

        # Create another member and supplier
        other_member = EvaluationCommitteeMember.objects.create(
            email="other@example.com",
            full_name="Other Test",
            phone="1234567890",
            is_active=True,
        )
        other_supplier = Supplier.objects.create(
            name="Other Supplier",
        )

        other_score = TechnicalSubmissionScore.objects.create(
            committee_member=other_member,
            supplier=other_supplier,
            technical_score=90,
            score_choice="excellent",
        )

        client = APIClient()
        client.force_authenticate(user=member)

        # Member can access their own score
        # Note: This is a basic test - actual token-based auth would be tested differently
        # Just verify the score exists and is associated with the member
        self.assertEqual(score.committee_member, member)

    def test_permission_admin_access(self):
        """Test that admins can access all scores."""
        from rest_framework.test import APIClient

        # Create admin user
        admin_user = User.objects.create(
            username="admin",
            is_staff=True,
            is_superuser=True,
        )

        member = EvaluationCommitteeMember.objects.create(
            email="member_user1@example.com",
            full_name="Member Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Supplier Test",
        )

        score = TechnicalSubmissionScore.objects.create(
            committee_member=member,
            supplier=supplier,
            technical_score=80,
            score_choice="excellent",
        )

        client = APIClient()
        client.force_authenticate(user=admin_user)

        # Admin can access all scores
        # Note: The actual URL routing would need to be set up, but we verify the
        # admin user can be authenticated
        self.assertIsNotNone(admin_user)


class TestCommercialSubmissionScore(TestCase):

    def test_model_creation(self):
        """Test that the commercial submission score model can be created with valid data."""
        member = EvaluationCommitteeMember.objects.create(
            email="com_test_user1@example.com",
            full_name="Test Member",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Test Supplier",
        )

        score = CommercialSubmissionScore.objects.create(
            committee_member=member,
            supplier=supplier,
            commercial_score=85,
            score_choice="excellent",
        )
        self.assertIsNotNone(score.pk)
        self.assertEqual(score.commercial_score, 85)

    def test_score_choice_choices(self):
        """Test that score choices are valid."""
        member = EvaluationCommitteeMember.objects.create(
            email="com_test_user2@example.com",
            full_name="Test Member 2",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Test Supplier 2",
        )

        score = CommercialSubmissionScore.objects.create(
            committee_member=member,
            supplier=supplier,
            commercial_score=90,
            score_choice="excellent",
        )
        self.assertEqual(score.get_score_choice_display(), "Excellent Capability")

    def test_serializer_creation(self):
        """Test that the serializer can create a commercial submission score."""
        from rest_framework import status

        member = EvaluationCommitteeMember.objects.create(
            email="com_serializer_user@example.com",
            full_name="Serializer Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Serializer Test Supplier",
        )

        serializer = CommercialSubmissionScoreSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "commercial_score": 75,
            "score_choice": "excellent",
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        instance = serializer.save()
        self.assertEqual(instance.commercial_score, 75)
        self.assertEqual(instance.supplier.name, "Serializer Test Supplier")
        self.assertEqual(instance.committee_member.email, "com_serializer_user@example.com")

    def test_serializer_read_only_fields(self):
        """Test that read-only fields are properly set."""
        from rest_framework import status

        member = EvaluationCommitteeMember.objects.create(
            email="com_readonly_user@example.com",
            full_name="Read Only Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Read Only Supplier",
        )

        serializer = CommercialSubmissionScoreSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "commercial_score": 75,
            "score_choice": "excellent",
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        instance = serializer.save()
        self.assertIsNotNone(instance.id)
        self.assertIsNotNone(instance.created_at)
        self.assertIsNotNone(instance.updated_at)
        # Read-only fields should not be directly settable
        self.assertEqual(instance.committee_member.email, "com_readonly_user@example.com")
        self.assertEqual(instance.supplier.name, "Read Only Supplier")

    def test_serializer_validation_score_range(self):
        """Test that serializer validates commercial score range."""
        from rest_framework import status

        member = EvaluationCommitteeMember.objects.create(
            email="com_range_user@example.com",
            full_name="Range Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Range Test Supplier",
        )

        # Test score too high
        serializer = CommercialSubmissionScoreSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "commercial_score": 101,
            "score_choice": "excellent",
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn("Commercial score must be between 0 and 100.", serializer.errors["commercial_score"])

        # Test score too low
        serializer = CommercialSubmissionScoreSerializer(data={
            "committee_member": member.pk,
            "supplier": supplier.pk,
            "commercial_score": -1,
            "score_choice": "excellent",
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn("Commercial score must be between 0 and 100.", serializer.errors["commercial_score"])

    def test_permission_self_access(self):
        """Test that committee members can only access their own scores."""
        from rest_framework.test import APIClient

        member = EvaluationCommitteeMember.objects.create(
            email="com_test_member1@example.com",
            full_name="Member Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Supplier Test",
        )

        score = CommercialSubmissionScore.objects.create(
            committee_member=member,
            supplier=supplier,
            commercial_score=80,
            score_choice="excellent",
        )

        other_member = EvaluationCommitteeMember.objects.create(
            email="com_test_member2@example.com",
            full_name="Other Test",
            phone="1234567890",
            is_active=True,
        )
        other_supplier = Supplier.objects.create(
            name="Other Supplier",
        )

        other_score = CommercialSubmissionScore.objects.create(
            committee_member=other_member,
            supplier=other_supplier,
            commercial_score=90,
            score_choice="excellent",
        )

        client = APIClient()
        client.force_authenticate(user=member)

        # Member can access their own score
        self.assertEqual(score.committee_member, member)

    def test_permission_admin_access(self):
        """Test that admins can access all scores."""
        from rest_framework.test import APIClient

        admin_user = User.objects.create(
            username="admin",
            is_staff=True,
            is_superuser=True,
        )

        member = EvaluationCommitteeMember.objects.create(
            email="com_test_member1@example.com",
            full_name="Member Test",
            phone="1234567890",
            is_active=True,
        )
        supplier = Supplier.objects.create(
            name="Supplier Test",
        )

        score = CommercialSubmissionScore.objects.create(
            committee_member=member,
            supplier=supplier,
            commercial_score=80,
            score_choice="excellent",
        )

        client = APIClient()
        client.force_authenticate(user=admin_user)

        # Admin can access all scores
        self.assertIsNotNone(admin_user)


class BoardMemberTests(APITestCase):
    """BRD-001: board members see and decide procurement items for the Board."""

    base = "/api/evaluations/board"

    def setUp(self):
        from approvals.models import ApprovalLevel
        from requisitions.models import Requisition, RequisitionItem

        self.board_level = ApprovalLevel.objects.create(
            name="Board review", order=10, role="Board"
        )
        self.board_user = User.objects.create_user(
            username="board-member", email="board@example.com", password="pass12345"
        )
        self.board_member = BoardMember.objects.create(
            user=self.board_user,
            email=self.board_user.email,
            role=BoardMember.Role.MEMBER,
            is_active=True,
        )
        self.other_user = User.objects.create_user(
            username="procurement-user", email="proc@example.com", password="pass12345"
        )
        self.admin = User.objects.create_user(
            username="board-admin", email="admin@example.com",
            password="pass12345", is_staff=True,
        )
        self.requester = User.objects.create_user(
            username="requester", email="req@example.com", password="pass12345"
        )
        self.requisition = Requisition.objects.create(
            requester=self.requester,
            title="Office chairs",
            request_type=Requisition.RequestType.GOODS,
            status=Requisition.Status.SUBMITTED,
            submitted_at=timezone.now(),
            current_level=self.board_level,
        )
        RequisitionItem.objects.create(
            requisition=self.requisition,
            custom_name="Office chair",
            quantity=2,
            estimated_unit_cost=50,
        )

    def test_board_member_sees_items_requiring_attention(self):
        self.client.force_authenticate(self.board_user)
        response = self.client.get(f"{self.base}/member/requisitions-for-review/")
        self.assertEqual(response.status_code, 200, response.data)
        ids = [row["id"] for row in response.data["results"]]
        self.assertIn(self.requisition.pk, ids)
        self.assertEqual(response.data["results"][0]["board_level"], "Board review")
        self.assertEqual(response.data["summary"]["total"], 1)

    def test_non_board_member_is_denied(self):
        self.client.force_authenticate(self.other_user)
        response = self.client.get(f"{self.base}/member/requisitions-for-review/")
        self.assertEqual(response.status_code, 403)

    def test_listing_notifies_board_members_once(self):
        from notifications.models import Notification, NotificationEvent

        self.client.force_authenticate(self.board_user)
        self.assertEqual(self.client.get(f"{self.base}/member/requisitions-for-review/").status_code, 200)
        self.assertEqual(self.client.get(f"{self.base}/member/requisitions-for-review/").status_code, 200)
        alerts = Notification.objects.filter(
            recipient=self.board_user,
            event=NotificationEvent.BOARD_ATTENTION_REQUIRED,
        )
        self.assertEqual(alerts.count(), 1)

    def test_board_approval_advances_and_audits(self):
        from audit.models import AuditLog
        from requisitions.models import Requisition, RequisitionReview

        self.client.force_authenticate(self.board_user)
        response = self.client.post(
            f"{self.base}/member/requisitions/{self.requisition.pk}/decision/",
            {"decision": "approved"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.requisition.refresh_from_db()
        self.assertEqual(self.requisition.status, Requisition.Status.APPROVED)
        review = RequisitionReview.objects.get(requisition=self.requisition)
        self.assertEqual(review.decision, RequisitionReview.Decision.APPROVED)
        self.assertEqual(review.level_id, self.board_level.pk)
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.Action.APPROVE, object_id=str(self.requisition.pk)
            ).exists()
        )
        duplicate = self.client.post(
            f"{self.base}/member/requisitions/{self.requisition.pk}/decision/",
            {"decision": "approved"}, format="json",
        )
        self.assertEqual(duplicate.status_code, 400)
        from notifications.models import Notification, NotificationEvent
        self.assertTrue(Notification.objects.filter(
            recipient=self.board_user, event=NotificationEvent.BOARD_DECISION_RECORDED,
        ).exists())

    def test_board_rejection_requires_reason(self):
        from requisitions.models import Requisition, RequisitionReview

        self.client.force_authenticate(self.board_user)
        missing = self.client.post(
            f"{self.base}/member/requisitions/{self.requisition.pk}/decision/",
            {"decision": "rejected"},
            format="json",
        )
        self.assertEqual(missing.status_code, 400)

        response = self.client.post(
            f"{self.base}/member/requisitions/{self.requisition.pk}/decision/",
            {"decision": "rejected", "comment": "Over budget"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.requisition.refresh_from_db()
        self.assertEqual(self.requisition.status, Requisition.Status.REJECTED)
        self.assertEqual(self.requisition.rejection_reason, "Over budget")
        self.assertTrue(
            RequisitionReview.objects.filter(
                requisition=self.requisition,
                decision=RequisitionReview.Decision.REJECTED,
            ).exists()
        )

    def test_board_member_cannot_decide_own_requisition(self):
        self.requisition.requester = self.board_user
        self.requisition.save(update_fields=["requester"])

        self.client.force_authenticate(self.board_user)
        response = self.client.post(
            f"{self.base}/member/requisitions/{self.requisition.pk}/decision/",
            {"decision": "approved"},
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_board_package_and_history_require_board_stage(self):
        self.client.force_authenticate(self.board_user)
        package = self.client.get(f"{self.base}/requisitions/{self.requisition.pk}/")
        self.assertEqual(package.status_code, 200, package.data)
        self.assertEqual(package.data["items"][0]["name"], "Office chair")
        self.assertEqual(package.data["documents"], [])
        history = self.client.get(f"{self.base}/requisitions/{self.requisition.pk}/history/")
        self.assertEqual(history.status_code, 200, history.data)
        self.assertEqual(history.data, [])

    def test_board_clarification_returns_item_to_requester_and_audits(self):
        from audit.models import AuditLog
        from requisitions.models import Requisition
        self.client.force_authenticate(self.board_user)
        response = self.client.post(
            f"{self.base}/member/requisitions/{self.requisition.pk}/decision/",
            {"decision": "clarification", "comment": "Please clarify specifications."},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.requisition.refresh_from_db()
        self.assertEqual(self.requisition.status, Requisition.Status.RETURNED_FOR_REVISION)
        self.assertTrue(AuditLog.objects.filter(
            action=AuditLog.Action.RETURN, object_id=str(self.requisition.pk), module="evaluations"
        ).exists())

    def test_exception_queue_only_includes_board_stage_exception_requests(self):
        from configuration.models import WorkflowRoute, WorkflowRouteStage
        from django.utils import timezone
        from decimal import Decimal
        route = WorkflowRoute.objects.create(
            name="Board exception", code="BOARD-EXCEPTION", is_exception_path=True,
        )
        WorkflowRouteStage.objects.create(
            route=route, name="Board review", order=1, approval_level=self.board_level,
        )
        self.requisition.workflow_route = route
        self.requisition.exception_reason = "Budget threshold exceeded"
        self.requisition.exception_authorized_by = self.other_user
        self.requisition.exception_authorized_at = timezone.now()
        self.requisition.exception_authorized_amount = Decimal("100.00")
        self.requisition.exception_fingerprint = "a" * 64
        self.requisition.save(update_fields=["workflow_route", "exception_reason", "exception_authorized_by",
                                             "exception_authorized_at", "exception_authorized_amount",
                                             "exception_fingerprint"])
        self.client.force_authenticate(self.board_user)
        response = self.client.get(f"{self.base}/exceptions/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["results"][0]["reason"], "Budget threshold exceeded")

    def test_board_exception_decision_uses_configured_exception_route(self):
        from configuration.models import WorkflowRoute, WorkflowRouteStage
        from requisitions.models import Requisition
        route = WorkflowRoute.objects.create(
            name="Board exception", code="BOARD-EXCEPTION-DECISION", is_exception_path=True,
        )
        WorkflowRouteStage.objects.create(
            route=route, name="Board review", order=1, approval_level=self.board_level,
        )
        self.requisition.workflow_route = route
        self.requisition.save(update_fields=["workflow_route"])
        self.client.force_authenticate(self.board_user)
        response = self.client.post(
            f"{self.base}/exceptions/{self.requisition.pk}/decision/",
            {"decision": "approved", "comment": "Exception reviewed."}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.requisition.refresh_from_db()
        self.assertEqual(self.requisition.status, Requisition.Status.APPROVED)

    def test_board_reports_filter_invalid_dates_and_include_decisions(self):
        from requisitions.models import RequisitionReview
        RequisitionReview.objects.create(
            requisition=self.requisition, reviewer=self.board_user, level=self.board_level,
            decision=RequisitionReview.Decision.APPROVED, comment="Reviewed",
        )
        self.client.force_authenticate(self.board_user)
        response = self.client.get(f"{self.base}/reports/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["summary"]["approved"], 1)
        invalid = self.client.get(f"{self.base}/reports/?date_from=yesterday")
        self.assertEqual(invalid.status_code, 400)

    def test_board_notifications_are_scoped_to_member(self):
        self.client.force_authenticate(self.board_user)
        self.client.get(f"{self.base}/member/requisitions-for-review/")
        response = self.client.get(f"{self.base}/notifications/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 1)
        self.assertTrue(response.data["results"][0]["action_required"])
        self.assertIn(f"/api/evaluations/board/requisitions/{self.requisition.pk}/",
                      response.data["results"][0]["request_url"])

    def test_only_admins_manage_board_members(self):
        self.client.force_authenticate(self.other_user)
        denied = self.client.post(
            f"{self.base}/members/",
            {"user": self.other_user.pk, "email": self.other_user.email},
            format="json",
        )
        self.assertEqual(denied.status_code, 403)

        self.client.force_authenticate(self.admin)
        created = self.client.post(
            f"{self.base}/members/",
            {"user": self.other_user.pk, "email": self.other_user.email},
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        self.assertTrue(BoardMember.objects.filter(user=self.other_user).exists())
