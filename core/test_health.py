"""P2(b): public health checks."""

from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase
from django.urls import get_resolver, reverse


class P2HealthTests(TestCase):
    def test_p2_liveness_is_public_and_touches_no_database(self):
        with self.assertNumQueries(0):
            response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertIn("no-cache", response["Cache-Control"])

    def test_p2_readiness_checks_the_database(self):
        with self.assertNumQueries(1):
            response = self.client.get("/healthz/ready")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_p2_readiness_failure_hides_exception_text(self):
        with patch("core.health.connection.cursor", side_effect=DatabaseError("password=hunter2 host=db.internal")):
            with self.assertLogs("django.request", level="ERROR"):
                response = self.client.get("/healthz/ready")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": "unavailable"})
        self.assertNotIn(b"hunter2", response.content)

    def test_p2_health_checks_accept_only_get(self):
        for path in ("/healthz", "/healthz/ready"):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path).status_code, 405)

    def test_p2_repeated_calls_are_not_throttled(self):
        for _ in range(30):
            self.assertEqual(self.client.get("/healthz").status_code, 200)

    def test_p2_health_routes_sit_outside_the_api_prefix(self):
        names = {pattern.name: str(pattern.pattern) for pattern in get_resolver().url_patterns if getattr(pattern, "name", None)}
        self.assertEqual(names["healthz"], "healthz")
        self.assertEqual(names["healthz-ready"], "healthz/ready")
        self.assertEqual(reverse("healthz"), "/healthz")
