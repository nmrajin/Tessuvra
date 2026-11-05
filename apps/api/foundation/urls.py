from django.urls import path

from .api import (
    ActivityView,
    BootstrapView,
    ConfigurationView,
    LoginView,
    LogoutView,
    PublishView,
    SessionView,
    WorkReferenceView,
)

urlpatterns = [
    path("session/", SessionView.as_view()),
    path("auth/login/", LoginView.as_view()),
    path("auth/logout/", LogoutView.as_view()),
    path(
        "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/bootstrap/", BootstrapView.as_view()
    ),
    path(
        "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/configuration/",
        ConfigurationView.as_view(),
    ),
    path(
        "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/configuration/<uuid:revision_id>/publish/",
        PublishView.as_view(),
    ),
    path(
        "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/work-references/",
        WorkReferenceView.as_view(),
    ),
    path("tenants/<uuid:tenant_id>/companies/<uuid:company_id>/activity/", ActivityView.as_view()),
]
