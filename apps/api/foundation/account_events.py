"""Personal account security events: recorded best effort, never fatal to authentication."""

import ipaddress
import logging

from django.db import transaction
from rest_framework.throttling import BaseThrottle

from .models import AccountEvent

logger = logging.getLogger(__name__)
USER_AGENT_LIMIT = 300


def client_ip(request):
    """Same derivation as API throttling: honours REST_FRAMEWORK NUM_PROXIES (ERP_TRUST_PROXY)."""
    if request is None:
        return None
    try:
        value = BaseThrottle().get_ident(request)
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return None


def client_agent(request):
    if request is None:
        return ""
    agent = request.META.get("HTTP_USER_AGENT", "")
    return "".join(ch for ch in agent if ch.isprintable())[:USER_AGENT_LIMIT]


def record_account_event(user, kind, request=None):
    """Record one event for an existing account. Metadata is limited to network hints.

    A savepoint keeps a recording failure from aborting the surrounding identity transaction.
    """
    if user is None or getattr(user, "pk", None) is None:
        return None
    try:
        with transaction.atomic():
            return AccountEvent.objects.create(
                user_id=user.pk,
                kind=kind,
                ip_address=client_ip(request),
                user_agent=client_agent(request),
            )
    except Exception:  # noqa: BLE001 - authentication must not depend on this table
        logger.warning("Could not record account event %s.", kind, exc_info=False)
        return None
