from django.http import JsonResponse
from django.urls import Resolver404, resolve
from rest_framework.exceptions import NotFound

from .tenancy import _database_scope, tenant_scope


class TenantContextMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.tenant = None
        # Never inherit context from a previous request or an enclosing task.
        with _database_scope(None):
            try:
                match = resolve(request.path_info)
                tenant_id = match.kwargs.get("tenant_id")
            except Resolver404:
                tenant_id = None
            if request.path_info.startswith("/admin/"):
                selected = request.GET.get("tenant")
                posted = request.POST.get("_tenant") if request.method == "POST" else None
                if selected and posted and selected != posted:
                    return self.error("Customer context changed. Reopen the form.", 409)
                tenant_id = selected or posted
            if tenant_id and request.user.is_authenticated:
                try:
                    with tenant_scope(request.user, tenant_id) as tenant:
                        request.tenant = tenant
                        return self.get_response(request)
                except NotFound:
                    return self.error("Customer account not found.", 404)
            return self.get_response(request)

    @staticmethod
    def error(detail, status):
        return JsonResponse(
            {"code": "tenant_context", "detail": detail, "fields": {}}, status=status
        )
