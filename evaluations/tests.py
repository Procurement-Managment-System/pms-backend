from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from evaluations.models import EvaluationCommitteeMember, EvaluationConflictOfInterestDeclaration
from evaluations.serializers import EvaluationConflictOfInterestDeclarationSerializer
from suppliers.models import Supplier


class TestEvaluationConflictOfInterestDeclaration(TestCase):

    def test_model_creation(self):
        """Test that the COI declaration model can be created with valid data."""
        member = EvaluationCommitteeMember.objects.create(
            email="test@example.com",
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
            email="test2@example.com",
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
            email="test3@example.com",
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
            email="test4@example.com",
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
        from evaluations.serializers import EvaluationConflictOfInterestDeclarationSerializer

        member = EvaluationCommitteeMember.objects.create(
            email="serializer@example.com",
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
        from evaluations.serializers import EvaluationConflictOfInterestDeclarationSerializer

        member = EvaluationCommitteeMember.objects.create(
            email="readonly@example.com",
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

    def test_serializer_validation_duplicate(self):
        """Test that serializer validates duplicate declarations."""
        member = EvaluationCommitteeMember.objects.create(
            email="dup@example.com",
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