from django.conf import settings
from django.core.checks import Error, Tags, register
from django.db import DatabaseError

from .tenancy import runtime_role_is_safe


@register(Tags.database, deploy=True)
def tenant_runtime_check(app_configs, **kwargs):
    if not settings.ERP_ENFORCE_RUNTIME_ROLE:
        return []
    try:
        safe = runtime_role_is_safe()
    except DatabaseError:
        safe = False
    if safe:
        return []
    return [
        Error(
            "Tenant database isolation is not ready for the runtime role.",
            hint=(
                "Apply migrations separately, then use a non-owner PostgreSQL role "
                "without privileged role memberships."
            ),
            id="tessuvra.E001",
        )
    ]
