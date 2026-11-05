from django.conf import settings

from .models import TenantMembership


def admin_tenants(request):
    choices = TenantMembership.objects.none()
    if request.user.is_authenticated and request.user.is_staff:
        choices = (
            TenantMembership.objects.select_related("tenant")
            .filter(
                user=request.user,
                is_active=True,
                tenant__is_active=True,
            )
            .order_by("tenant__name")
        )
        if settings.ERP_DEPLOYMENT_MODE == "standalone":
            choices = choices.filter(tenant_id=settings.ERP_STANDALONE_TENANT_ID)
    return {"admin_tenant_choices": choices}
