from django.conf import settings
from django.contrib.auth import login, update_session_auth_hash
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import schema
from .api import StrictInput
from .security import (
    begin_enrollment,
    change_password,
    confirm_enrollment,
    disable_factor,
    mark_session,
    pending_user,
    regenerate_recovery_codes,
    security_for,
    verify_factor,
)


class CodeInput(StrictInput, serializers.Serializer):
    code = serializers.CharField(max_length=64)


class PasswordInput(StrictInput, serializers.Serializer):
    password = serializers.CharField(trim_whitespace=False, max_length=256)


class DisableInput(CodeInput):
    password = serializers.CharField(trim_whitespace=False, max_length=256)


class PasswordChangeInput(PasswordInput):
    new_password = serializers.CharField(trim_whitespace=False, max_length=256)
    code = serializers.CharField(max_length=64, default="", allow_blank=True)


def values(schema, request):
    serializer = schema(data=request.data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


@method_decorator(csrf_protect, name="dispatch")
class SecurityView(APIView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "security"

    @extend_schema(
        operation_id="security_status", responses={200: schema.SecurityRead, **schema.ERRORS}
    )
    def get(self, request):
        security = security_for(request.user)
        return Response(
            {
                "enabled": bool(security.confirmed_at),
                "recovery_codes_remaining": len(security.recovery_hashes),
            }
        )

    @extend_schema(
        operation_id="security_setup",
        responses={200: schema.AuthenticatorSetup, **schema.ERRORS},
        request=PasswordInput,
    )
    def post(self, request):
        return Response(begin_enrollment(request.user, **values(PasswordInput, request)))


class ConfirmView(SecurityView):
    http_method_names = ["post", "options"]

    @extend_schema(
        operation_id="security_confirm",
        responses={200: schema.RecoveryCodesRead, **schema.ERRORS},
        request=CodeInput,
    )
    def post(self, request):
        security_for(request.user)
        security, codes = confirm_enrollment(request.user, **values(CodeInput, request))
        request.session.cycle_key()
        mark_session(request, security)
        return Response({"recovery_codes": codes})


class RecoveryCodesView(SecurityView):
    http_method_names = ["post", "options"]

    @extend_schema(
        operation_id="security_replace_recovery_codes",
        responses={200: schema.RecoveryCodesRead, **schema.ERRORS},
        request=DisableInput,
    )
    def post(self, request):
        security, codes = regenerate_recovery_codes(
            request.user,
            expected_version=request.session.get("security_version"),
            **values(DisableInput, request),
        )
        request.session.cycle_key()
        mark_session(request, security, renew_expiry=False)
        return Response({"recovery_codes": codes})


class DisableView(SecurityView):
    http_method_names = ["post", "options"]

    @extend_schema(
        operation_id="security_disable",
        responses={
            200: inline_serializer(
                "FactorDisabled", fields={"enabled": serializers.BooleanField()}
            ),
            **schema.ERRORS,
        },
        request=DisableInput,
    )
    def post(self, request):
        security = disable_factor(request.user, **values(DisableInput, request))
        request.session.cycle_key()
        mark_session(request, security)
        return Response({"enabled": False})


class PasswordChangeView(SecurityView):
    http_method_names = ["post", "options"]

    @extend_schema(
        operation_id="security_change_password",
        responses={204: None, **schema.ERRORS},
        request=PasswordChangeInput,
    )
    def post(self, request):
        user, security = change_password(
            request.user,
            expected_version=request.session.get("security_version", 0),
            **values(PasswordChangeInput, request),
        )
        update_session_auth_hash(request, user)
        mark_session(request, security, renew_expiry=False)
        return Response(status=204)


class VerifyView(SecurityView):
    http_method_names = ["post", "options"]
    permission_classes = [AllowAny]

    @extend_schema(
        operation_id="auth_verify_mfa",
        responses={
            200: inline_serializer(
                "FactorVerified", fields={"authenticated": serializers.BooleanField()}
            ),
            **schema.ERRORS,
        },
        request=CodeInput,
    )
    def post(self, request):
        data = values(CodeInput, request)
        user = pending_user(request)
        security = verify_factor(user, **data)
        request.session.flush()
        login(request, user, backend=settings.AUTHENTICATION_BACKENDS[0])
        request.session.set_expiry(None)
        mark_session(request, security)
        return Response({"authenticated": True})
