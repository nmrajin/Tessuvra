from datetime import timedelta

from django.contrib.auth.backends import ModelBackend
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .account_events import record_account_event
from .models import AccountEvent, LoginBucket, User


def locked_login_bucket(email):
    key = salted_hmac("tessuvra.login", email, algorithm="sha256").hexdigest()
    LoginBucket.objects.get_or_create(key=key)
    return LoginBucket.objects.select_for_update().get(pk=key)


class LimitedModelBackend(ModelBackend):
    @transaction.atomic
    def authenticate(self, request, username=None, password=None, **kwargs):
        email = kwargs.get("email", username) or ""
        if password is None or not isinstance(email, str):
            return None
        email = email.strip().lower()
        bucket = locked_login_bucket(email)
        now = timezone.now()
        if bucket.locked_until and bucket.locked_until > now:
            return None
        if bucket.updated_at < now - timedelta(minutes=5):
            bucket.failures = 0
        user = super().authenticate(request, username=email, password=password)
        if user is not None:
            bucket.failures = 0
            bucket.locked_until = None
        else:
            bucket.failures += 1
            if bucket.failures >= 5:
                bucket.locked_until = now + timedelta(minutes=5)
            # Same lookup for unknown and known emails; only an existing account gets a row.
            # Attempts rejected while locked are not recorded, which bounds rows per lockout.
            existing = User.objects.filter(email__iexact=email).first()
            if existing is not None:
                record_account_event(existing, AccountEvent.Kind.LOGIN_FAILED, request)
        bucket.save()
        return user
