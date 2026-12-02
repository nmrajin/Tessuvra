from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_variables
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import schema
from .access import (
    PERMISSIONS,
    accept_invitation,
    change_member,
    create_invitation,
    email_invitation,
    invitation_path,
    require_permission,
    revoke_invitation,
    save_role,
)
from .api import StrictInput, TenantAPIView
from .mail import EmailUnavailable, require_mail
from .models import CompanyRole, Invitation, Membership
from .security_api import values


class RoleInput(StrictInput, serializers.Serializer):
    name = serializers.CharField(max_length=80)
    permissions = serializers.ListField(
        child=serializers.ChoiceField(choices=list(PERMISSIONS)), max_length=len(PERMISSIONS)
    )


class GrantInput(StrictInput, serializers.Serializer):
    role = serializers.ChoiceField(choices=["admin", "member"], default="member")
    custom_role_id = serializers.UUIDField(allow_null=True, default=None)


class InviteInput(GrantInput):
    email = serializers.EmailField(max_length=254)


class InviteEmailInput(StrictInput, serializers.Serializer):
    token = serializers.RegexField(r"\A[A-Za-z0-9_-]{43}\Z")


class MemberInput(GrantInput):
    is_active = serializers.BooleanField()


class AcceptInput(StrictInput, serializers.Serializer):
    tenant_id = serializers.UUIDField()
    token = serializers.CharField(min_length=40, max_length=128)
    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(
        max_length=256, trim_whitespace=False, required=False, default=""
    )


def role_data(role):
    return {"id": str(role.pk), "name": role.name, "permissions": role.permissions}


class RolesView(TenantAPIView):
    @extend_schema(
        operation_id="access_roles", responses={200: schema.RoleDirectory, **schema.ERRORS}
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "access.manage")
        return Response(
            {
                "permissions": PERMISSIONS,
                "roles": [role_data(r) for r in CompanyRole.objects.filter(company_id=company_id)],
            }
        )

    @extend_schema(
        operation_id="access_role_create",
        responses={201: schema.RoleRead, **schema.ERRORS},
        request=RoleInput,
    )
    def post(self, request, company_id):
        role = save_role(request.user, company_id, **values(RoleInput, request))
        return Response(role_data(role), status=201)


class RoleView(TenantAPIView):
    @extend_schema(
        operation_id="access_role_update",
        responses={200: schema.RoleRead, **schema.ERRORS},
        request=RoleInput,
    )
    def put(self, request, company_id, role_id):
        role = save_role(request.user, company_id, role_id=role_id, **values(RoleInput, request))
        return Response(role_data(role))


class MembersView(TenantAPIView):
    @extend_schema(
        operation_id="access_members",
        responses={200: schema.page_schema("MemberPage", schema.MemberRead), **schema.ERRORS},
        parameters=[schema.PAGE_PARAMETER],
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "access.manage")
        rows = (
            Membership.objects.filter(company_id=company_id)
            .select_related("user", "custom_role")
            .order_by("user__email")
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(rows, request)
        return paginator.get_paginated_response(
            [
                {
                    "id": m.pk,
                    "email": m.user.email,
                    "role": m.role,
                    "custom_role_id": str(m.custom_role_id) if m.custom_role_id else None,
                    "is_active": m.is_active,
                }
                for m in page
            ]
        )


class MemberView(TenantAPIView):
    @extend_schema(
        operation_id="access_member_change",
        responses={
            200: inline_serializer("MemberChanged", fields={"id": serializers.IntegerField()}),
            **schema.ERRORS,
        },
        request=MemberInput,
    )
    def put(self, request, company_id, member_id):
        member = change_member(request.user, company_id, member_id, **values(MemberInput, request))
        return Response({"id": member.pk})


class InvitationsView(TenantAPIView):
    @extend_schema(
        operation_id="access_invitations",
        responses={
            200: schema.page_schema("InvitationPage", schema.InvitationRead),
            **schema.ERRORS,
        },
        parameters=[schema.PAGE_PARAMETER],
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "access.manage")
        rows = Invitation.objects.filter(company_id=company_id)
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(rows, request)
        return paginator.get_paginated_response(
            [
                {
                    "id": str(i.pk),
                    "email": i.email,
                    "role": i.role,
                    "expires_at": i.expires_at,
                    "accepted_at": i.accepted_at,
                    "revoked_at": i.revoked_at,
                }
                for i in page
            ]
        )

    @extend_schema(
        operation_id="access_invitation_create",
        responses={201: schema.InvitationCreated, **schema.ERRORS},
        request=InviteInput,
    )
    def post(self, request, company_id):
        invitation, token = create_invitation(
            request.user, company_id, **values(InviteInput, request)
        )
        # Capability only returned once; a fragment keeps it out of access logs/referrers.
        return Response(
            {
                "id": str(invitation.pk),
                "accept_path": invitation_path(invitation, token),
                "expires_at": invitation.expires_at,
            },
            status=201,
        )


class InvitationView(TenantAPIView):
    @extend_schema(operation_id="access_invitation_revoke", responses={204: None, **schema.ERRORS})
    def delete(self, request, company_id, invitation_id):
        revoke_invitation(request.user, company_id, invitation_id)
        return Response(status=204)


class InvitationEmailView(TenantAPIView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "invitation_email"

    @extend_schema(
        operation_id="access_invitation_email",
        request=InviteEmailInput,
        responses={204: None, 503: schema.FoundationError, **schema.ERRORS},
    )
    @sensitive_variables()
    def post(self, request, company_id, invitation_id):
        require_permission(request.user, company_id, "access.manage")
        require_mail()
        if not email_invitation(
            request.user, company_id, invitation_id, **values(InviteEmailInput, request)
        ):
            raise EmailUnavailable()
        return Response(status=204)


@method_decorator(csrf_protect, name="dispatch")
class AcceptView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "invitation"

    @extend_schema(
        operation_id="auth_invitation_accept",
        responses={
            200: inline_serializer(
                "InvitationAccepted", fields={"accepted": serializers.BooleanField()}
            ),
            **schema.ERRORS,
        },
        request=AcceptInput,
    )
    def post(self, request):
        accept_invitation(request.user, **values(AcceptInput, request), request=request)
        return Response({"accepted": True})
