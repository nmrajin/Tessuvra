from django.contrib import admin
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import include, path

from .health import readiness

admin.site.site_header = "Tessuvra ERP · Company administration"
admin.site.site_title = "Tessuvra ERP"

urlpatterns = [
    path("health/", lambda request: JsonResponse({"status": "ok"})),
    path("ready/", readiness),
    path("admin/login/", lambda request: redirect("/login")),
    path("admin/password_change/", lambda request: redirect("/security")),
    path("admin/", admin.site.urls),
    path("api/v1/", include("foundation.urls")),
    path("api/v1/", include("masters.urls")),
    path("api/v1/", include("purchasing.urls")),
    path("api/v1/", include("accounting.urls")),
    path("api/v1/", include("sales.urls")),
]
