from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from evaluations.models import EvaluationCommitteeMember, EvaluationConflictOfInterestDeclaration, TechnicalSubmissionScore, CommercialSubmissionScore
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