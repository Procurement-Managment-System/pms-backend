"""Suppliers reset a forgotten password with a code emailed to them."""

import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase
from rest_framework.throttling import ScopedRateThrottle

from .models import Supplier, SupplierAccount

User = get_user_model()
REQUEST = "/api/suppliers/password-reset/request-code/"
CONFIRM = "/api/suppliers/password-reset/confirm/"
NEW_PASSWORD = "Fresh-Supplier-Pass-91"


@override_settings(PMS_SSO_ENABLED=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class SupplierPasswordResetTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()  # the shared request limit must not carry over between tests
        self.supplier_user = User.objects.create_user(
            "acme", email="sales@acme.example", password="Old-Supplier-Pass-12",
        )
        self.supplier_user.groups.add(Group.objects.get_or_create(name="Supplier")[0])
        supplier = Supplier.objects.create(name="Acme Supplies", email="sales@acme.example")
        SupplierAccount.objects.create(user=self.supplier_user, supplier=supplier, is_primary=True)

    def request_code(self, email="sales@acme.example"):
        response = self.client.post(REQUEST, {"email": email}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def emailed_code(self):
        return re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()

    def test_supplier_resets_their_password_and_signs_in_with_it(self):
        self.request_code("Sales@Acme.example")
        self.assertEqual(mail.outbox[-1].to, ["sales@acme.example"])
        self.assertIn("password reset", mail.outbox[-1].subject)
        response = self.client.post(CONFIRM, {
            "email": "sales@acme.example", "code": self.emailed_code(),
            "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD,
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        login = APIClient().post("/api/auth/login/", {"identifier": "sales@acme.example", "password": NEW_PASSWORD},
                                 format="json")
        self.assertEqual(login.status_code, 200, login.content)

    def test_same_answer_and_no_email_for_staff_or_unknown_addresses(self):
        staff = User.objects.create_user("staff", email="staff@greenhillacademy.ac.ug", password="Staff-Pass-12345")
        staff.groups.add(Group.objects.get_or_create(name="Finance")[0])
        answers = {self.request_code(email).data["detail"]
                   for email in ("staff@greenhillacademy.ac.ug", "nobody@example.com")}
        self.assertEqual(len(answers), 1)
        self.assertEqual(mail.outbox, [])
        response = self.client.post(CONFIRM, {
            "email": "staff@greenhillacademy.ac.ug", "code": "123456",
            "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD,
        }, format="json")
        self.assertEqual(response.status_code, 400)
        staff.refresh_from_db()
        self.assertTrue(staff.check_password("Staff-Pass-12345"))

    def test_wrong_code_mismatch_and_weak_password_change_nothing(self):
        self.request_code()
        code = self.emailed_code()
        cases = [
            {"code": "000000" if code != "000000" else "111111", "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD},
            {"code": code, "password": NEW_PASSWORD, "password_confirm": "Different-Pass-91"},
            {"code": code, "password": "password", "password_confirm": "password"},
        ]
        from django.core.cache import cache
        for case in cases:
            cache.clear()  # these checks, not the hourly request limit, are under test
            response = self.client.post(CONFIRM, {"email": "sales@acme.example", **case}, format="json")
            self.assertEqual(response.status_code, 400, case)
        self.supplier_user.refresh_from_db()
        self.assertTrue(self.supplier_user.check_password("Old-Supplier-Pass-12"))
        # The right code still works after those refusals, once.
        good = {"email": "sales@acme.example", "code": code, "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD}
        cache.clear()
        self.assertEqual(self.client.post(CONFIRM, good, format="json").status_code, 200)
        self.assertEqual(self.client.post(CONFIRM, good, format="json").status_code, 400)

    def test_a_new_password_ends_existing_sessions(self):
        signed_in = APIClient()
        self.assertEqual(signed_in.post("/api/auth/login/", {
            "identifier": "sales@acme.example", "password": "Old-Supplier-Pass-12"}, format="json").status_code, 200)
        self.request_code()
        self.client.post(CONFIRM, {"email": "sales@acme.example", "code": self.emailed_code(),
                                   "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD}, format="json")
        self.assertIsNone(signed_in.get("/api/auth/session/").json().get("user"))

    @patch.dict(ScopedRateThrottle.THROTTLE_RATES, {"supplier_registration": "5/hour"})
    def test_requests_are_rate_limited(self):
        # Pin the production default; a developer's .env may raise it locally.
        for _ in range(5):
            self.request_code("nobody@example.com")
        self.assertEqual(self.client.post(REQUEST, {"email": "nobody@example.com"}, format="json").status_code, 429)
