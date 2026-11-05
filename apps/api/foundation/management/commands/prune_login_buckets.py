from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from foundation.models import LoginBucket


class Command(BaseCommand):
    help = "Remove inactive login buckets older than seven days; schedule daily."

    def handle(self, *args, **options):
        count, _ = LoginBucket.objects.filter(
            updated_at__lt=timezone.now() - timedelta(days=7)
        ).delete()
        self.stdout.write(f"Removed {count} inactive login buckets.")
