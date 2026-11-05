"""Password + TOTP authentication with persistent replay/guess protection."""

import base64
import hashlib
import secrets
import time
from datetime import timedelta

import pyotp
from cryptography.fernet import Fernet, MultiFernet
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from .models import User, UserSecurity


def cipher():
    keys = settings.ERP_MFA_ENCRYPTION_KEYS
    if not keys:
        if not settings.ERP_MFA_ALLOW_DEVELOPMENT_KEY:
            raise ImproperlyConfigured("Set ERP_MFA_ENCRYPTION_KEYS to independent Fernet keys.")
        keys = [base64.urlsafe_b64encode(hashlib.sha256(settings.SECRET_KEY.encode()).digest())]
    return MultiFernet([Fernet(key) for key in keys])


def security_for(user):
    return UserSecurity.objects.get_or_create(user=user)[0]


def session_verified(request, security=None):
    if not request.user.is_authenticated:
        return False
    security = security or security_for(request.user)
    if security.version == 0 and not security.confirmed_at:
        return True
    return request.session.get("security_version") == security.version and (
        not security.confirmed_at or request.session.get("mfa_verified") is True
    )


def mark_session(request, security):
    request.session["security_version"] = security.version
    request.session["mfa_verified"] = bool(security.confirmed_at)
    request.session["last_activity"] = time.time()
    request.session.set_expiry(timezone.now() + timedelta(seconds=settings.SESSION_COOKIE_AGE))


def password_required(user, password):
    if not user.check_password(password):
        raise PermissionDenied("Current password is incorrect.")


def begin_enrollment(user, password):
    password_required(user, password)
    with transaction.atomic():
        security_for(user)
        security = UserSecurity.objects.select_for_update().get(user=user)
        if security.confirmed_at:
            raise PermissionDenied("MFA is already enabled.")
        # Starting a new setup must not reset account-wide failure/lockout counters.
        secret = pyotp.random_base32()
        security.pending_secret = cipher().encrypt(secret.encode()).decode()
        security.pending_expires_at = timezone.now() + timedelta(minutes=10)
        security.save(update_fields=["pending_secret", "pending_expires_at"])
    return {
        "secret": secret,
        "uri": pyotp.TOTP(secret).provisioning_uri(user.email, issuer_name="Tessuvra"),
    }


def consume_code(security, code, *, pending=False):
    """Caller holds row lock. False still commits failure counters."""
    now = timezone.now()
    if security.locked_until and security.locked_until > now:
        return False
    encrypted = security.pending_secret if pending else security.secret
    success = False
    if encrypted and code.isdigit() and len(code) == 6:
        totp = pyotp.TOTP(cipher().decrypt(encrypted.encode()).decode())
        counter = int(time.time()) // totp.interval
        for candidate in range(counter - 1, counter + 2):
            if candidate > security.last_counter and secrets.compare_digest(
                totp.at(candidate * 30), code
            ):
                security.last_counter = candidate
                success = True
                break
    elif not pending and security.confirmed_at and len(code) <= 64:
        for index, hashed in enumerate(security.recovery_hashes):
            if check_password(code, hashed):
                security.recovery_hashes.pop(index)
                success = True
                break
    if success:
        security.failures = 0
        security.locked_until = None
    else:
        security.failures += 1
        if security.failures >= 5:
            security.locked_until = now + timedelta(minutes=5)
    security.save()
    return success


def confirm_enrollment(user, code):
    codes = []
    with transaction.atomic():
        security = UserSecurity.objects.select_for_update().get(user=user)
        if (
            security.confirmed_at
            or not security.pending_expires_at
            or security.pending_expires_at <= timezone.now()
        ):
            raise PermissionDenied("Setup expired. Start again.")
        valid = consume_code(security, code, pending=True)
        if valid:
            codes = [secrets.token_hex(10) for _ in range(10)]
            security.secret = security.pending_secret
            security.pending_secret = ""
            security.pending_expires_at = None
            security.confirmed_at = timezone.now()
            security.recovery_hashes = [make_password(code) for code in codes]
            security.version += 1
            security.save()
    if not valid:
        raise PermissionDenied(
            "Code invalid, already used, or temporarily locked. Try again later."
        )
    return security, codes


def verify_factor(user, code):
    with transaction.atomic():
        security = UserSecurity.objects.select_for_update().get(user=user)
        valid = bool(security.confirmed_at) and consume_code(security, code)
    if not valid:
        raise PermissionDenied(
            "Code invalid, already used, or temporarily locked. Try again later."
        )
    return security


def disable_factor(user, password, code):
    password_required(user, password)
    with transaction.atomic():
        security = UserSecurity.objects.select_for_update().get(user=user)
        valid = bool(security.confirmed_at) and consume_code(security, code)
        if valid:
            security.secret = security.pending_secret = ""
            security.confirmed_at = security.pending_expires_at = None
            security.recovery_hashes = []
            security.last_counter = -1
            security.version += 1
            security.save()
    if not valid:
        raise PermissionDenied(
            "Code invalid, already used, or temporarily locked. Try again later."
        )
    return security


def pending_user(request):
    pending = request.session.get("pending_login", {})
    if time.time() - pending.get("issued", 0) > 300:
        raise PermissionDenied("Sign-in expired. Enter your password again.")
    user = User.objects.filter(pk=pending.get("user"), is_active=True).first()
    if not user or not secrets.compare_digest(
        user.get_session_auth_hash(), pending.get("hash", "")
    ):
        raise PermissionDenied("Sign-in expired. Enter your password again.")
    return user
