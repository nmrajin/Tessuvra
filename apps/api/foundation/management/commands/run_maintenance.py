import io
import logging
import time

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from foundation.tenancy import runtime_role_is_safe

logger = logging.getLogger(__name__)

TASKS = ("prune_login_buckets", "prune_account_events", "clearsessions")
DEFAULT_INTERVAL = 86400
MINIMUM_INTERVAL = 300


class Command(BaseCommand):
    help = "Run routine cleanup (login buckets, account events, expired sessions); schedule daily."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true", help="Repeat after each interval.")
        parser.add_argument(
            "--interval",
            type=int,
            default=DEFAULT_INTERVAL,
            help=f"Seconds between runs with --watch (minimum {MINIMUM_INTERVAL}).",
        )

    def handle(self, *args, **options):
        interval = options["interval"]
        if interval < MINIMUM_INTERVAL:
            raise CommandError(f"The interval must be at least {MINIMUM_INTERVAL} seconds.")
        if settings.ERP_ENFORCE_RUNTIME_ROLE and not runtime_role_is_safe():
            raise CommandError("Use the restricted Tessuvra runtime database role.")
        if not options["watch"]:
            failed = self.run_tasks()
            if failed:
                raise CommandError("Maintenance tasks failed: " + ", ".join(failed))
            return
        while True:
            self.run_tasks()
            close_old_connections()
            time.sleep(interval)

    def run_tasks(self):
        failed = []
        for name in TASKS:
            try:
                call_command(name, stdout=io.StringIO(), verbosity=0)
            except Exception as error:
                logger.error("Maintenance task %s failed (%s).", name, type(error).__name__)
                self.stdout.write(f"{name}: failed")
                failed.append(name)
            else:
                self.stdout.write(f"{name}: ok")
        return failed
