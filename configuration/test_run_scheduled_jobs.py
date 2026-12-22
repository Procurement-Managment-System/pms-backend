"""P4(f): the scheduler runs each maintenance command on its interval."""

from io import StringIO
from unittest.mock import call, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from configuration.management.commands.run_scheduled_jobs import job_intervals

COMMANDS = ["sync_greenhill_access", "clearsessions", "activate_organisations", "record_pending_deliveries", "sync_pending_grns"]


class P4SchedulerTests(SimpleTestCase):
    def test_p4_default_intervals(self):
        self.assertEqual(job_intervals({}), {
            "sync_greenhill_access": 300,
            "clearsessions": 86400,
            "activate_organisations": 3600,
            "record_pending_deliveries": 900,
            "sync_pending_grns": 900,
            "process_finance_notifications": 0,
        })

    def test_p4_intervals_come_from_the_environment(self):
        intervals = job_intervals({"SCHEDULE_SYNC_PENDING_GRNS_SECONDS": "60", "SCHEDULE_CLEARSESSIONS_SECONDS": "0",
                                   "SCHEDULE_FINANCE_NOTIFICATIONS_SECONDS": "300"})
        self.assertEqual((intervals["sync_pending_grns"], intervals["clearsessions"],
                          intervals["process_finance_notifications"]), (60, 0, 300))

    def test_p4_invalid_intervals_are_refused(self):
        for value in ("soon", "-5"):
            with self.subTest(value=value), self.assertRaises(CommandError):
                job_intervals({"SCHEDULE_SYNC_PENDING_GRNS_SECONDS": value})

    def test_p4_once_runs_every_enabled_job(self):
        with patch("configuration.management.commands.run_scheduled_jobs.call_command") as runner, \
                patch.dict("os.environ", {}, clear=False):
            call_command("run_scheduled_jobs", once=True, stdout=StringIO())
        self.assertEqual(runner.call_args_list, [call(name) for name in COMMANDS])

    def test_p4_disabled_jobs_do_not_run(self):
        with patch("configuration.management.commands.run_scheduled_jobs.call_command") as runner, \
                patch.dict("os.environ", {"SCHEDULE_CLEARSESSIONS_SECONDS": "0", "SCHEDULE_FINANCE_NOTIFICATIONS_SECONDS": "60"}):
            call_command("run_scheduled_jobs", once=True, stdout=StringIO())
        enabled = [name for name in COMMANDS if name != "clearsessions"]
        self.assertEqual(runner.call_args_list, [call(name) for name in enabled] + [call("process_finance_notifications")])

    def test_p4_a_failing_job_does_not_stop_the_others(self):
        def runner(name, *args):
            if name == "activate_organisations":
                raise RuntimeError("database password=leak")

        output = StringIO()
        with patch("configuration.management.commands.run_scheduled_jobs.call_command", side_effect=runner) as mocked, \
                self.assertLogs("configuration.management.commands.run_scheduled_jobs", level="ERROR"):
            call_command("run_scheduled_jobs", once=True, stdout=output)
        self.assertEqual(mocked.call_count, len(COMMANDS))
        self.assertIn("1 failed", output.getvalue())

    def test_p4_every_scheduled_command_exists(self):
        from django.core.management import get_commands
        available = get_commands()
        for name in COMMANDS + ["process_finance_notifications"]:
            self.assertIn(name, available)
