from django.conf import settings
from django.contrib.auth import login
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .api import StrictInput
from .security import (
    begin_enrollment,
    confirm_enrollment,
    disable_factor,
    mark_session,
    pending_user,
    security_for,
    verify_factor,
)


class CodeInput(StrictInput, serializers.Serializer):
    code = serializers.CharField(max_length=64)


class PasswordInput(StrictInput, serializers.Serializer):
    password = serializers.CharField(trim_whitespace=False, max_length=256)


class DisableInput(CodeInput):
    password = serializers.CharField(trim_whitespace=False, max_length=256)


def values(schema, request):
    serializer = schema(data=request.data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


@method_decorator(csrf_protect, name="dispatch")
class SecurityView(APIView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "security"

    def get(self, request):
        security = security_for(request.user)
        return Response(
            {
                "enabled": bool(security.confirmed_at),
                "recovery_codes_remaining": len(security.recovery_hashes),
            }
        )

    def post(self, request):
        return Response(begin_enrollment(request.user, **values(PasswordInput, request)))


class ConfirmView(SecurityView):
    http_method_names = ["post", "options"]

    def post(self, request):
        security_for(request.user)
        security, codes = confirm_enrollment(request.user, **values(CodeInput, request))
        request.session.cycle_key()
        mark_session(request, security)
        return Response({"recovery_codes": codes})


class DisableView(SecurityView):
    http_method_names = ["post", "options"]

    def post(self, request):
        security = disable_factor(request.user, **values(DisableInput, request))
        request.session.cycle_key()
        mark_session(request, security)
        return Response({"enabled": False})


class VerifyView(SecurityView):
    http_method_names = ["post", "options"]
    permission_classes = [AllowAny]

    def post(self, request):
        data = values(CodeInput, request)
        user = pending_user(request)
        security = verify_factor(user, **data)
        request.session.flush()
        login(request, user, backend=settings.AUTHENTICATION_BACKENDS[0])
        request.session.set_expiry(None)
        mark_session(request, security)
        return Response({"authenticated": True})
