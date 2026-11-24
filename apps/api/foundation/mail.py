"""Transactional email built only from the operator-configured application origin."""

import logging
from datetime import timedelta
from smtplib import SMTPException

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import APIException

from .models import LoginBucket

logger = logging.getLogger(__name__)


class EmailUnavailable(APIException):
    status_code = 503
    default_code = "email_unavailable"
    default_detail = "Email delivery is currently unavailable."


def mail_enabled():
    return bool(settings.EMAIL_HOST and settings.ERP_PUBLIC_ORIGIN)


def require_mail():
    if not mail_enabled():
        raise EmailUnavailable()


@transaction.atomic
def claim_email_slot(namespace, subject, *, minutes):
    """Share an opaque per-recipient or per-invitation cooldown across workers."""
    key = salted_hmac(namespace, subject, algorithm="sha256").hexdigest()
    LoginBucket.objects.get_or_create(key=key)
    bucket = LoginBucket.objects.select_for_update().get(pk=key)
    now = timezone.now()
    if bucket.locked_until and bucket.locked_until > now:
        return False
    bucket.locked_until = now + timedelta(minutes=minutes)
    bucket.save(update_fields=["locked_until", "updated_at"])
    return True


@sensitive_variables()
def send_link(email, subject, intro, path, expiry):
    url = settings.ERP_PUBLIC_ORIGIN + path
    message = (
        f"{intro}\n\n{url}\n\n{expiry}\n\nIf you did not expect this email, you can ignore it."
    )
    try:
        return send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [email]) == 1
    except (OSError, SMTPException):
        logger.warning("Tessuvra could not deliver a transactional email.")
        return False
