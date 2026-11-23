"""P4(b): sign-in attempts are limited per client address and username."""

import json
import logging

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from .login_throttle import THROTTLED_MESSAGE

User = get_user_model()
URL = "/api/auth/login/"


class CapturedLogs(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(self.format(record))


class P4LoginThrottleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(username="p4-valid", password="P4-Valid-Password-77!")
        self.logs = CapturedLogs()
        logging.getLogger().addHandler(self.logs)
        self.addCleanup(logging.getLogger().removeHandler, self.logs)

    def attempt(self, username, password, address="10.0.0.1"):
        return self.client.post(
            URL, json.dumps({"username": username, "password": password}),
            content_type="application/json", REMOTE_ADDR=address,
        )

    def test_p4_default_rate_allows_ten_attempts_then_429(self):
        for _ in range(10):
            self.assertEqual(self.attempt("p4-valid", "wrong-password").status_code, 401)
        blocked = self.attempt("p4-valid", "wrong-password")
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json(), {"detail": THROTTLED_MESSAGE})
        self.assertGreaterEqual(int(blocked["Retry-After"]), 1)

    @override_settings(LOGIN_THROTTLE_RATE="3/m")
    def test_p4_someone_elses_failures_do_not_block_a_valid_user(self):
        for _ in range(4):
            self.attempt("p4-attacker-target", "guess", address="10.0.0.9")
        self.assertEqual(self.attempt("p4-attacker-target", "guess", address="10.0.0.9").status_code, 429)
        # Same address, different username, and same username from another address.
        self.assertEqual(self.attempt("p4-valid", "P4-Valid-Password-77!", address="10.0.0.9").status_code, 200)
        self.assertEqual(self.attempt("p4-attacker-target", "guess", address="10.0.0.10").status_code, 401)

    @override_settings(LOGIN_THROTTLE_RATE="3/m")
    def test_p4_throttled_correct_password_is_still_refused(self):
        for _ in range(3):
            self.attempt("p4-valid", "wrong-password")
        response = self.attempt("p4-valid", "P4-Valid-Password-77!")
        self.assertEqual(response.status_code, 429)
        self.assertNotIn("_auth_user_id", self.client.session)

    @override_settings(LOGIN_THROTTLE_RATE="2/m")
    def test_p4_username_case_and_spaces_share_one_limit(self):
        self.attempt("P4-Valid", "x")
        self.attempt(" p4-valid ", "x")
        self.assertEqual(self.attempt("p4-VALID", "x").status_code, 429)

    @override_settings(LOGIN_THROTTLE_RATE="1/m")
    def test_p4_no_password_or_session_value_is_logged(self):
        self.attempt("p4-valid", "Secret-Attempt-1")
        self.attempt("p4-valid", "Secret-Attempt-2")
        self.assertEqual(self.attempt("p4-valid", "P4-Valid-Password-77!").status_code, 429)
        logged = "\n".join(self.logs.messages)
        for value in ("Secret-Attempt-1", "Secret-Attempt-2", "P4-Valid-Password-77!"):
            self.assertNotIn(value, logged)
        session_cookie = self.client.cookies.get("greenhill_pms_sessionid")
        if session_cookie is not None:
            self.assertNotIn(session_cookie.value, logged)
