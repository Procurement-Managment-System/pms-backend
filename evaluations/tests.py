from datetime import timedelta
from django.utils import timezone
from django.contrib.auth.models import Group
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from users.models import User
from suppliers.models import Supplier
from .models import (
    EvaluationCommitteeMember,
    EvaluationAccessToken,
    SupplierEvaluation,
)
from .serializers import (
    EvaluationCommitteeMemberSerializer,
    EvaluationAccessTokenSerializer,
    SupplierEvaluationSerializer,
)


def make_user(name):
    field = User.USERNAME_FIELD
    value = f"{name}@example.com" if field == "email" else name
    return User.objects.create_user(**{field: value}, password="pass12345")


class EvaluationCommitteeMemberModelTests(APITestCase):
    def test_create_committee_member(self):
        member = EvaluationCommitteeMember.objects.create(
            email="alice@example.com",
            full_name="Alice Member",
            phone="+256700000000",
            is_active=True,
        )
        self.assertEqual(member.email, "alice@example.com")
        self.assertEqual(member.full_name, "Alice Member")
        self.assertTrue(member.is_active)

    def test_email_case_insensitive_unique(self):
        EvaluationCommitteeMember.objects.create(
            email="ALICE@example.com", full_name="Alice Member"
        )
        with self.assertRaises(Exception):
            EvaluationCommitteeMember.objects.create(
                email="alice@example.com", full_name="Alice Duplicate"
            )


class EvaluationAccessTokenModelTests(APITestCase):
    def setUp(self):
        self.member = EvaluationCommitteeMember.objects.create(
            email="bob@example.com", full_name="Bob Member"
        )

    def test_token_is_valid_when_not_used_and_not_expired(self):
        token = EvaluationAccessToken.objects.create(
            committee_member=self.member,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.assertTrue(token.is_valid)

    def test_token_is_invalid_when_used(self):
        token = EvaluationAccessToken.objects.create(
            committee_member=self.member,
            expires_at=timezone.now() + timedelta(hours=1),
            is_used=True,
        )
        self.assertFalse(token.is_valid)

    def test_token_is_invalid_when_expired(self):
        token = EvaluationAccessToken.objects.create(
            committee_member=self.member,
            expires_at=timezone.now() - timedelta(hours=1),
        )
        self.assertFalse(token.is_valid)

    def test_token_is_invalid_when_member_inactive(self):
        self.member.is_active = False
        self.member.save()
        token = EvaluationAccessToken.objects.create(
            committee_member=self.member,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.assertFalse(token.is_valid)


class SupplierEvaluationModelTests(APITestCase):
    def setUp(self):
        self.member = EvaluationCommitteeMember.objects.create(
            email="carol@example.com", full_name="Carol Member"
        )
        self.supplier = Supplier.objects.create(
            name="Test Supplier",
            email="supplier@example.com",
        )

    def test_create_supplier_evaluation(self):
        evaluation = SupplierEvaluation.objects.create(
            committee_member=self.member,
            supplier=self.supplier,
            criteria="Price, technical, delivery.",
            score="85.50",
            recommendation=SupplierEvaluation.Recommendation.AWARD,
            notes="Looks good.",
        )
        self.assertEqual(evaluation.score, "85.50")
        self.assertEqual(evaluation.recommendation, "award")
        self.assertEqual(evaluation.committee_member, self.member)
        self.assertEqual(evaluation.supplier, self.supplier)

    def test_score_out_of_range_rejected(self):
        with self.assertRaises(Exception):
            SupplierEvaluation.objects.create(
                committee_member=self.member,
                supplier=self.supplier,
                criteria="Price.",
                score="101.00",
                recommendation=SupplierEvaluation.Recommendation.AWARD,
            )

    def test_one_evaluation_per_member_per_supplier(self):
        SupplierEvaluation.objects.create(
            committee_member=self.member,
            supplier=self.supplier,
            criteria="Price.",
            score="80.00",
            recommendation=SupplierEvaluation.Recommendation.AWARD,
        )
        with self.assertRaises(Exception):
            SupplierEvaluation.objects.create(
                committee_member=self.member,
                supplier=self.supplier,
                criteria="Price again.",
                score="90.00",
                recommendation=SupplierEvaluation.Recommendation.REJECT,
            )


class SupplierEvaluationSerializerTests(APITestCase):
    def setUp(self):
        self.member = EvaluationCommitteeMember.objects.create(
            email="dave@example.com", full_name="Dave Member"
        )
        self.supplier = Supplier.objects.create(
            name="Test Supplier", email="supplier@example.com"
        )

    def test_valid_serializer(self):
        serializer = SupplierEvaluationSerializer(
            data={
                "supplier": self.supplier.pk,
                "criteria": "Price, technical.",
                "score": "90.00",
                "recommendation": "award",
                "notes": "Good supplier.",
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_score_above_100_invalid(self):
        serializer = SupplierEvaluationSerializer(
            data={
                "supplier": self.supplier.pk,
                "criteria": "Price.",
                "score": "101.00",
                "recommendation": "award",
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("score", serializer.errors)

    def test_score_below_0_invalid(self):
        serializer = SupplierEvaluationSerializer(
            data={
                "supplier": self.supplier.pk,
                "criteria": "Price.",
                "score": "-1.00",
                "recommendation": "award",
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("score", serializer.errors)


class CommitteeMemberSerializerTests(APITestCase):
    def test_duplicate_email_rejected(self):
        EvaluationCommitteeMember.objects.create(
            email="eve@example.com", full_name="Eve Member"
        )
        serializer = EvaluationCommitteeMemberSerializer(
            data={"email": "EVE@example.com", "full_name": "Eve Duplicate"}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("email", serializer.errors)


class SupplierEvaluationViewTests(APITestCase):
    BASE_URL = "/api/evaluations/"

    def setUp(self):
        self.member = EvaluationCommitteeMember.objects.create(
            email="frank@example.com", full_name="Frank Member"
        )
        self.other_member = EvaluationCommitteeMember.objects.create(
            email="grace@example.com", full_name="Grace Member"
        )
        self.supplier = Supplier.objects.create(
            name="Test Supplier", email="supplier@example.com"
        )
        self.token = EvaluationAccessToken.objects.create(
            committee_member=self.member,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.other_token = EvaluationAccessToken.objects.create(
            committee_member=self.other_member,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.evaluation = SupplierEvaluation.objects.create(
            committee_member=self.member,
            supplier=self.supplier,
            criteria="Price, technical.",
            score="85.00",
            recommendation=SupplierEvaluation.Recommendation.AWARD,
            notes="Good.",
        )

    def test_list_evaluations_with_valid_token(self):
        response = self.client.get(
            f"{self.BASE_URL}{self.token.token}/evaluations/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)

    def test_list_evaluations_with_invalid_token(self):
        response = self.client.get(
            f"{self.BASE_URL}00000000-0000-0000-0000-000000000000/evaluations/"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_list_evaluations_with_expired_token(self):
        expired_token = EvaluationAccessToken.objects.create(
            committee_member=self.member,
            expires_at=timezone.now() - timedelta(hours=1),
        )
        response = self.client.get(
            f"{self.BASE_URL}{expired_token.token}/evaluations/"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_list_evaluations_with_used_token(self):
        self.token.is_used = True
        self.token.save()
        response = self.client.get(
            f"{self.BASE_URL}{self.token.token}/evaluations/"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_evaluation_with_valid_token(self):
        other_supplier = Supplier.objects.create(
            name="Other Supplier", email="other@example.com"
        )
        response = self.client.post(
            f"{self.BASE_URL}{self.token.token}/evaluations/",
            {
                "supplier": other_supplier.pk,
                "criteria": "Price, delivery.",
                "score": "92.50",
                "recommendation": "rebid",
                "notes": "Needs work.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["score"], "92.50")
        self.assertEqual(response.data["recommendation"], "rebid")

    def test_create_evaluation_score_out_of_range(self):
        response = self.client.post(
            f"{self.BASE_URL}{self.token.token}/evaluations/",
            {
                "supplier": self.supplier.pk,
                "criteria": "Price.",
                "score": "101.00",
                "recommendation": "award",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_retrieve_own_evaluation(self):
        response = self.client.get(
            f"{self.BASE_URL}{self.token.token}/evaluations/{self.evaluation.pk}/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], self.evaluation.pk)

    def test_cannot_retrieve_other_member_evaluation(self):
        other_eval = SupplierEvaluation.objects.create(
            committee_member=self.other_member,
            supplier=self.supplier,
            criteria="Price.",
            score="70.00",
            recommendation=SupplierEvaluation.Recommendation.REJECT,
        )
        response = self.client.get(
            f"{self.BASE_URL}{self.token.token}/evaluations/{other_eval.pk}/"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_create_evaluation_duplicate_member_supplier(self):
        response = self.client.post(
            f"{self.BASE_URL}{self.token.token}/evaluations/",
            {
                "supplier": self.supplier.pk,
                "criteria": "Duplicate.",
                "score": "50.00",
                "recommendation": "award",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class AdminCommitteeMemberViewTests(APITestCase):
    def setUp(self):
        self.admin = make_user("admin-user")
        self.admin.is_staff = True
        self.admin.is_superuser = True
        self.admin.save()
        self.client.force_authenticate(self.admin)

    def test_admin_can_list_committee_members(self):
        response = self.client.get("/api/evaluations/committee-members/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_admin_can_create_committee_member(self):
        response = self.client.post(
            "/api/evaluations/committee-members/",
            {
                "email": "heidi@example.com",
                "full_name": "Heidi Member",
                "phone": "+256700111222",
                "is_active": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            EvaluationCommitteeMember.objects.filter(
                email="heidi@example.com"
            ).exists()
        )

    def test_non_admin_cannot_create_committee_member(self):
        user = make_user("regular-user")
        self.client.force_authenticate(user)
        response = self.client.post(
            "/api/evaluations/committee-members/",
            {
                "email": "ivan@example.com",
                "full_name": "Ivan Member",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class AdminAccessTokenViewTests(APITestCase):
    def setUp(self):
        self.admin = make_user("admin-token-user")
        self.admin.is_staff = True
        self.admin.is_superuser = True
        self.admin.save()
        self.client.force_authenticate(self.admin)
        self.member = EvaluationCommitteeMember.objects.create(
            email="judy@example.com", full_name="Judy Member"
        )

    def test_admin_can_list_access_tokens(self):
        response = self.client.get("/api/evaluations/access-tokens/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_admin_can_create_access_token(self):
        future = timezone.now() + timedelta(days=7)
        response = self.client.post(
            "/api/evaluations/access-tokens/",
            {
                "committee_member": self.member.pk,
                "expires_at": future.isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            EvaluationAccessToken.objects.filter(
                committee_member=self.member
            ).exists()
        )

    def test_expired_token_creation_rejected(self):
        past = timezone.now() - timedelta(days=1)
        response = self.client.post(
            "/api/evaluations/access-tokens/",
            {
                "committee_member": self.member.pk,
                "expires_at": past.isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
