"""P4(a, e): start script migration flag and compose healthchecks."""

import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import yaml
from django.test import SimpleTestCase

BASE_DIR = Path(__file__).resolve().parent.parent
STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "$CALLS"
"""


class P4StartScriptTests(SimpleTestCase):
    def run_start(self, **environment):
        shell = shutil.which("sh")
        if shell is None and os.name == "nt":
            git = shutil.which("git")
            if git:
                candidate = Path(git).resolve().parent.parent / "usr" / "bin" / "sh.exe"
                if candidate.is_file():
                    shell = str(candidate)
        if shell is None:
            self.skipTest("A POSIX shell is required for deployment-script tests.")
        with tempfile.TemporaryDirectory(prefix="pms-p4-start-") as folder:
            calls = Path(folder) / "calls"
            for name in ("python", "gunicorn"):
                path = Path(folder) / name
                path.write_text(STUB, newline="\n")
                path.chmod(path.stat().st_mode | stat.S_IEXEC)
            env = {"PATH": f"{folder}:/usr/bin:/bin", "CALLS": str(calls), **environment}
            command = [shell, str(BASE_DIR / "docker" / "start.sh")]
            if os.name == "nt":
                env.update({key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in os.environ})
                env["PMS_TEST_BIN"] = folder
                command = [shell, "-c", 'PATH="/usr/bin:/bin"; export PATH; '
                           'CALLS="$(cygpath -u "$CALLS")"; export CALLS; '
                           'PATH="$(cygpath -u "$PMS_TEST_BIN"):$PATH"; export PATH; '
                           'exec sh "$(cygpath -u "$1")"', "pms-start-test", str(BASE_DIR / "docker" / "start.sh")]
            result = subprocess.run(command, cwd=BASE_DIR, env=env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return calls.read_text().splitlines()

    def test_p4_default_start_keeps_running_migrations(self):
        self.assertEqual(self.run_start(), [
            "python manage.py collectstatic --noinput",
            "python manage.py migrate --noinput",
            "python manage.py sync_authorization",
            "python manage.py seed_default_department_budgets",
            "python manage.py bootstrap_cfo --from-env",
            "gunicorn core.wsgi:application --bind 0.0.0.0:8000 --workers 3 --timeout 120",
        ])

    def test_p4_true_keeps_migrations_and_port_is_respected(self):
        calls = self.run_start(RUN_MIGRATIONS_ON_START="True", PORT="9100")
        self.assertIn("python manage.py migrate --noinput", calls)
        self.assertEqual(calls[-1], "gunicorn core.wsgi:application --bind 0.0.0.0:9100 --workers 3 --timeout 120")

    def test_gunicorn_timeout_can_be_configured(self):
        calls = self.run_start(GUNICORN_TIMEOUT="180")
        self.assertTrue(calls[-1].endswith("--timeout 180"))

    def test_p4_false_skips_only_migrations(self):
        for value in ("false", "FALSE", "0", "no", "off"):
            with self.subTest(value=value):
                calls = self.run_start(RUN_MIGRATIONS_ON_START=value)
                self.assertNotIn("python manage.py migrate --noinput", calls)
                self.assertEqual(len(calls), 5)

    def test_p4_dockerfile_uses_the_start_script(self):
        self.assertIn('CMD ["sh", "docker/start.sh"]', (BASE_DIR / "Dockerfile").read_text())


class P4ComposeTests(SimpleTestCase):
    def load(self, name):
        return yaml.safe_load((BASE_DIR / name).read_text())

    def test_p4_backend_services_use_the_healthz_check(self):
        script = (BASE_DIR / "docker" / "healthcheck.py").read_text()
        self.assertIn("/healthz", script)
        for name in ("docker-compose.yml", "docker-compose.prod.yml"):
            with self.subTest(file=name):
                backend = self.load(name)["services"]["backend"]
                self.assertEqual(backend["healthcheck"]["test"], ["CMD", "python", "docker/healthcheck.py"])

    def test_p4_existing_services_are_unchanged(self):
        prod = self.load("docker-compose.prod.yml")["services"]
        self.assertEqual(prod["finance-notifications"]["command"],
                         ["python", "manage.py", "process_finance_notifications", "--watch"])
        self.assertNotIn("profiles", prod["backend"])
        self.assertEqual(prod["scheduler"]["profiles"], ["scheduler"])
        dev = self.load("docker-compose.yml")["services"]
        self.assertEqual(dev["db"]["healthcheck"]["test"][0], "CMD-SHELL")
        self.assertEqual(dev["db"]["healthcheck"]["start_period"], "10m")
        self.assertEqual(dev["backend"]["environment"]["DATABASE_URL"], "")
        self.assertEqual(dev["backend"]["environment"]["DB_HOST"], "db")

    def test_p4_healthcheck_host_comes_from_allowed_hosts(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("p4_healthcheck", BASE_DIR / "docker" / "healthcheck.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.health_host({"ALLOWED_HOSTS": "api.example.test,localhost"}), "api.example.test")
        self.assertEqual(module.health_host({"APP_DOMAIN": "pms.example.test", "ALLOWED_HOSTS": "x"}), "pms.example.test")
        self.assertEqual(module.health_host({"ALLOWED_HOSTS": "*"}), "localhost")
        self.assertEqual(module.health_host({"ALLOWED_HOSTS": ".example.test"}), "example.test")
        self.assertEqual(module.main({"PORT": "1"}), 1)

    def test_p4_healthz_is_exempt_from_https_redirects(self):
        from django.conf import settings
        self.assertIn(r"^healthz", settings.SECURE_REDIRECT_EXEMPT)
