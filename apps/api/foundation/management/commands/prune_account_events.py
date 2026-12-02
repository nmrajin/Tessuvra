from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from foundation.models import AccountEvent

RETENTION = timedelta(days=180)


class Command(BaseCommand):
    help = "Remove personal account security events older than 180 days; schedule daily."

    def handle(self, *args, **options):
        count, _ = AccountEvent.objects.filter(occurred_at__lt=timezone.now() - RETENTION).delete()
        self.stdout.write(f"Removed {count} account security events.")
