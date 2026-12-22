"""Run the periodic management commands on intervals read from the environment.

Uses only the standard library. Each job runs in this process, one after
another; a failing job is logged and the others keep running. An interval of
0 disables a job.
"""

import logging
import os
import time

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

logger = logging.getLogger(__name__)

# name, command, arguments, environment variable, default seconds
JOBS = (
    # Roles, placements and shop grants from GreenHill Auth decide who
    # approves and reviews, so keep them current for people not signed in.
    ("sync_greenhill_access", "sync_greenhill_access", (), "SCHEDULE_SYNC_GREENHILL_ACCESS_SECONDS", 300),
    ("clearsessions", "clearsessions", (), "SCHEDULE_CLEARSESSIONS_SECONDS", 86400),
    ("activate_organisations", "activate_organisations", (), "SCHEDULE_ACTIVATE_ORGANISATIONS_SECONDS", 3600),
    ("record_pending_deliveries", "record_pending_deliveries", (), "SCHEDULE_RECORD_PENDING_DELIVERIES_SECONDS", 900),
    ("sync_pending_grns", "sync_pending_grns", (), "SCHEDULE_SYNC_PENDING_GRNS_SECONDS", 900),
    # The production compose file already runs this worker with --watch, so
    # it is off here unless an interval is set.
    ("process_finance_notifications", "process_finance_notifications", (), "SCHEDULE_FINANCE_NOTIFICATIONS_SECONDS", 0),
)


def job_intervals(environ=None):
    environ = os.environ if environ is None else environ
    intervals = {}
    for name, _command, _args, variable, default in JOBS:
        raw = environ.get(variable, "").strip()
        try:
            seconds = int(raw) if raw else default
        except ValueError as exc:
            raise CommandError(f"{variable} must be a whole number of seconds.") from exc
        if seconds < 0:
            raise CommandError(f"{variable} cannot be negative.")
        intervals[name] = seconds
    return intervals


def run_job(name):
    command, args = next((command, args) for job, command, args, _variable, _default in JOBS if job == name)
    close_old_connections()
    try:
        call_command(command, *args)
    except Exception:
        logger.exception("Scheduled job %s failed", name)
        return False
    finally:
        close_old_connections()
    return True


class Command(BaseCommand):
    help = "Run scheduled maintenance commands on intervals set by SCHEDULE_*_SECONDS variables."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run every enabled job once and exit.")
        parser.add_argument("--tick", type=int, default=30, help="Seconds between due-job checks.")

    def handle(self, *args, **options):
        intervals = job_intervals()
        enabled = [name for name, seconds in intervals.items() if seconds > 0]
        if options["once"]:
            failures = [name for name in enabled if not run_job(name)]
            self.stdout.write(f"Ran {len(enabled)} scheduled jobs; {len(failures)} failed.")
            return
        next_run = {name: 0.0 for name in enabled}
        self.stdout.write("Scheduler started: " + ", ".join(f"{name} every {intervals[name]}s" for name in enabled))
        while True:
            now = time.monotonic()
            for name in enabled:
                if now >= next_run[name]:
                    run_job(name)
                    next_run[name] = time.monotonic() + intervals[name]
            time.sleep(max(1, options["tick"]))
