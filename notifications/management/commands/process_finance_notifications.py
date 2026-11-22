import logging
import signal
from threading import Event

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from notifications.services import process_finance_notifications


class Command(BaseCommand):
    help = "Apply approval cover and escalation alerts for all stages. Schedule every five minutes."

    def add_arguments(self, parser):
        parser.add_argument("--max-attempts", type=int, default=3)
        parser.add_argument("--watch", action="store_true", help="Run continuously as a deployment worker.")
        parser.add_argument("--interval", type=int, default=300, help="Seconds between checks in watch mode.")

    def handle(self, *args, **options):
        if not 1 <= options["max_attempts"] <= 10:
            raise CommandError("--max-attempts must be between 1 and 10.")
        if not 5 <= options["interval"] <= 3600:
            raise CommandError("--interval must be between 5 and 3600 seconds.")
        if not options["watch"]:
            self.run_once(options)
            return
        stopped = Event()
        previous = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        for signum in previous:
            signal.signal(signum, lambda *_: stopped.set())
        try:
            while not stopped.is_set():
                close_old_connections()
                try:
                    self.run_once(options)
                except Exception:
                    # The web container may still be migrating at startup; retry next cycle.
                    logging.getLogger(__name__).exception("Finance notification processing failed")
                if stopped.wait(options["interval"]):
                    break
        finally:
            close_old_connections()
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def run_once(self, options):
        result = process_finance_notifications(max_attempts=options["max_attempts"])
        from configuration.budget_alerts import process_budget_alerts
        budget_alerts = process_budget_alerts()
        from evaluations.committee_api import process_committee_reminders
        committee_reminders = process_committee_reminders()
        self.stdout.write(self.style.SUCCESS(
            f"Finance notifications: {result['created']} created, "
            f"{result['retried']} deliveries retried, {result['skipped']} invalid workflows skipped; "
            f"{budget_alerts} budget alerts created; {committee_reminders} committee reminders sent."
        ))
