import time
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import Resolver404, resolve
from django.utils import timezone
from rest_framework.exceptions import NotFound

from .tenancy import _database_scope, tenant_scope


class SecuritySessionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from .security import security_for, session_verified

        if request.user.is_authenticated:
            security = security_for(request.user)
            now = time.time()
            last_activity = request.session.get("last_activity")
            expired = (
                last_activity is not None
                and now - last_activity > settings.ERP_SESSION_IDLE_SECONDS
            )
            if expired or not session_verified(request, security):
                logout(request)
            else:
                if last_activity is None:
                    request.session.set_expiry(
                        timezone.now() + timedelta(seconds=settings.SESSION_COOKIE_AGE)
                    )
                if last_activity is None or now - last_activity >= 60:
                    request.session["last_activity"] = now
            if request.user.is_authenticated and (
                request.path_info.startswith("/admin/")
                and settings.ERP_REQUIRE_ADMIN_MFA
                and not security.confirmed_at
            ):
                response = redirect("/security")
            else:
                response = self.get_response(request)
        else:
            response = self.get_response(request)
        if request.path_info.startswith(("/api/", "/admin/")):
            response["Cache-Control"] = "no-store"
            response["Referrer-Policy"] = "same-origin"
            response["X-Content-Type-Options"] = "nosniff"
            response["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            response["Cross-Origin-Opener-Policy"] = "same-origin"
            response["X-Robots-Tag"] = "noindex, nofollow"
            if request.path_info.startswith("/admin/"):
                response["Content-Security-Policy"] = (
                    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
                    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
                )
        return response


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
