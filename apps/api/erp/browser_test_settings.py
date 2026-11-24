"""Real-backend browser tests make burst logins from one loopback address."""

import os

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

if outbox := os.environ.get("ERP_TEST_MAIL_DIR"):
    EMAIL_HOST = "local-browser-test"
    ERP_PUBLIC_ORIGIN = "http://127.0.0.1:5173"
    DEFAULT_FROM_EMAIL = "tessuvra@example.test"
    EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
    EMAIL_FILE_PATH = outbox
