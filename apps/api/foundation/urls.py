from django.urls import path

from .access_api import (
    AcceptView,
    InvitationEmailView,
    InvitationsView,
    InvitationView,
    MembersView,
    MemberView,
    RolesView,
    RoleView,
)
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
from .password_reset_api import PasswordResetConfirmView, PasswordResetRequestView
from .security_api import (
    AccountEventsView,
    ConfirmView,
    DisableView,
    PasswordChangeView,
    RecoveryCodesView,
    SecurityView,
    VerifyView,
)

urlpatterns = [
    path("auth/security/", SecurityView.as_view()),
    path("auth/security/events/", AccountEventsView.as_view()),
    path("auth/security/confirm/", ConfirmView.as_view()),
    path("auth/security/disable/", DisableView.as_view()),
    path("auth/security/recovery-codes/", RecoveryCodesView.as_view()),
    path("auth/security/password/", PasswordChangeView.as_view()),
    path("auth/mfa/verify/", VerifyView.as_view()),
    path("auth/password-reset/request/", PasswordResetRequestView.as_view()),
    path("auth/password-reset/confirm/", PasswordResetConfirmView.as_view()),
    path("auth/invitations/accept/", AcceptView.as_view()),
    path("tenants/<uuid:tenant_id>/companies/<uuid:company_id>/roles/", RolesView.as_view()),
    path(
        "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/roles/<uuid:role_id>/",
        RoleView.as_view(),
    ),
    path("tenants/<uuid:tenant_id>/companies/<uuid:company_id>/members/", MembersView.as_view()),
    path(
        "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/members/<int:member_id>/",
        MemberView.as_view(),
    ),
    path(
        "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/invitations/",
        InvitationsView.as_view(),
    ),
    path(
        "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/invitations/<uuid:invitation_id>/",
        InvitationView.as_view(),
    ),
    path(
        "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/invitations/<uuid:invitation_id>/email/",
        InvitationEmailView.as_view(),
    ),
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
