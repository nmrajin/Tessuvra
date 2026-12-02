"""Email-based password reset that preserves existing MFA credentials."""

from datetime import timedelta

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from rest_framework import serializers

from .account_events import record_account_event
from .authentication import locked_login_bucket
from .mail import claim_email_slot, send_link
from .models import AccountEvent, PasswordResetRequest, User, UserSecurity
from .security import cipher, security_for

REQUEST_LIFETIME = timedelta(minutes=15)
INVALID_LINK = "This reset link is invalid or expired. Request a new one."


def deployment_key():
    return (
        str(settings.ERP_STANDALONE_TENANT_ID)
        if settings.ERP_DEPLOYMENT_MODE == "standalone"
        else "saas"
    )


class DeploymentResetToken(PasswordResetTokenGenerator):
    key_salt = "foundation.password_reset.DeploymentResetToken"

    def _make_hash_value(self, user, timestamp):
        return f"{super()._make_hash_value(user, timestamp)}|{deployment_key()}"


tokens = DeploymentResetToken()


def eligible_users():
    users = User.objects.filter(is_active=True)
    if settings.ERP_DEPLOYMENT_MODE == "standalone":
        users = users.filter(
            tenantmembership__tenant_id=settings.ERP_STANDALONE_TENANT_ID,
            tenantmembership__tenant__is_active=True,
            tenantmembership__is_active=True,
        )
    return users


@transaction.atomic
@sensitive_variables()
def queue_password_reset(email):
    email = email.strip().lower()
    deployment = deployment_key()
    if claim_email_slot(f"tessuvra.password_reset.{deployment}", email, minutes=3):
        PasswordResetRequest.objects.create(
            deployment=deployment,
            encrypted_email=cipher().encrypt(email.encode()).decode(),
            due_at=timezone.now(),
        )


@sensitive_variables()
def send_reset_email(row):
    try:
        email = cipher().decrypt(row.encrypted_email.encode()).decode()
    except InvalidToken:
        # A queue entry encrypted with a retired key cannot be delivered.
        return True
    user = eligible_users().filter(email=email).first()
    if not user or not user.has_usable_password():
        return True
    return send_link(
        user.email,
        "Reset your Tessuvra password",
        "Use this link to choose a new password for your Tessuvra account.",
        f"/reset-password#{user.pk}:{tokens.make_token(user)}",
        "This link expires in 30 minutes and works once.",
    )


@transaction.atomic
def process_reset_request(now):
    row = (
        PasswordResetRequest.objects.select_for_update(skip_locked=True)
        .filter(deployment=deployment_key(), due_at__lte=now)
        .order_by("due_at", "pk")
        .first()
    )
    if row is None:
        return False
    if row.created_at <= now - REQUEST_LIFETIME or send_reset_email(row) or row.attempts >= 2:
        row.delete()
    else:
        row.attempts += 1
        row.due_at = timezone.now() + timedelta(minutes=1 if row.attempts == 1 else 5)
        row.save(update_fields=["attempts", "due_at"])
    return True


@transaction.atomic
@sensitive_variables()
def reset_password(user_id, token, new_password, request=None):
    user = eligible_users().filter(pk=user_id).first()
    if not user or not user.has_usable_password() or not tokens.check_token(user, token):
        raise serializers.ValidationError({"token": [INVALID_LINK]})
    # Serialize against password login, including Django's password hasher upgrades.
    bucket = locked_login_bucket(user.email)
    # Follow the same identity lock order as signed-in password changes.
    security_for(user)
    security = UserSecurity.objects.select_for_update().get(user=user)
    user = eligible_users().select_for_update(of=("self",)).filter(pk=user_id).first()
    if not user or not user.has_usable_password() or not tokens.check_token(user, token):
        raise serializers.ValidationError({"token": [INVALID_LINK]})
    try:
        validate_password(new_password, user)
    except ValidationError as error:
        raise serializers.ValidationError({"new_password": error.messages}) from error
    user.set_password(new_password)
    user.save(update_fields=["password"])
    security.version += 1
    security.pending_secret = ""
    security.pending_expires_at = None
    security.save(update_fields=["version", "pending_secret", "pending_expires_at"])
    bucket.failures = 0
    bucket.locked_until = None
    bucket.save(update_fields=["failures", "locked_until", "updated_at"])
    record_account_event(user, AccountEvent.Kind.PASSWORD_RESET_COMPLETED, request)
