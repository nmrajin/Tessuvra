"""Real-backend browser tests make burst logins from one loopback address."""

from django.core.exceptions import ImproperlyConfigured

from . import settings as base
from .settings import *  # noqa: F403

if not base.DEBUG:
    raise ImproperlyConfigured("Browser-test settings require explicit development mode.")

# Keep the real password hasher, database lockouts and all business/auth services.
# The base settings retain the production/default 20/minute login IP limit.
REST_FRAMEWORK = {
    **base.REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {
        **base.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"],
        "login": "200/min",
    },
}
