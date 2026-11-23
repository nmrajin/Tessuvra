"""Public probes expose status only. Operational logs retain failure details."""

import logging
from functools import lru_cache

from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.http import JsonResponse
from django.views.decorators.http import require_safe

from foundation.tenancy import runtime_role_is_safe

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def required_migrations():
    return frozenset(MigrationLoader(None, ignore_no_migrations=True).graph.nodes)


@require_safe
def readiness(request):
    ready = False
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute("SET LOCAL statement_timeout = '3s'")
            cursor.execute("SELECT app, name FROM django_migrations")
            migrated = required_migrations().issubset(cursor.fetchall())
            safe_role = not settings.ERP_ENFORCE_RUNTIME_ROLE or runtime_role_is_safe()
            ready = migrated and safe_role
            if not ready:
                logger.warning(
                    "Readiness failed: migrations current=%s, runtime role safe=%s",
                    migrated,
                    safe_role,
                )
    except DatabaseError:
        logger.exception("Readiness database check failed")
    response = JsonResponse(
        {"status": "ready" if ready else "unavailable"}, status=200 if ready else 503
    )
    response["Cache-Control"] = "no-store"
    return response
