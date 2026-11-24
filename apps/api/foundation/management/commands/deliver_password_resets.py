import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone

from foundation.mail import mail_enabled
from foundation.password_reset import process_reset_request
from foundation.tenancy import runtime_role_is_safe


class Command(BaseCommand):
    help = "Deliver queued password reset messages with bounded retries."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true", help="Poll for new requests.")

    def handle(self, *args, **options):
        if not mail_enabled():
            raise CommandError("Configure Tessuvra email before running the password reset worker.")
        if settings.ERP_ENFORCE_RUNTIME_ROLE and not runtime_role_is_safe():
            raise CommandError("Use the restricted Tessuvra runtime database role.")
        while True:
            for _ in range(50):
                if not process_reset_request(timezone.now()):
                    break
            if not options["watch"]:
                return
            close_old_connections()
            time.sleep(5)
