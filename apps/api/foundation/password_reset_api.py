from django.contrib.auth import logout
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_variables
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import schema
from .api import StrictInput
from .mail import require_mail
from .password_reset import queue_password_reset, reset_password
from .security_api import values


class ResetRequestInput(StrictInput, serializers.Serializer):
    email = serializers.EmailField(max_length=254)


class ResetConfirmInput(StrictInput, serializers.Serializer):
    user_id = serializers.UUIDField()
    token = serializers.RegexField(r"\A[0-9a-z]{1,13}-[0-9a-f]{32}\Z", max_length=46)
    new_password = serializers.CharField(max_length=256, trim_whitespace=False)


@method_decorator(csrf_protect, name="dispatch")
class PasswordResetRequestView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "password_reset"

    @extend_schema(
        operation_id="auth_password_reset_request",
        request=ResetRequestInput,
        responses={202: None, 503: schema.FoundationError, **schema.ERRORS},
    )
    @sensitive_variables()
    def post(self, request):
        require_mail()
        queue_password_reset(**values(ResetRequestInput, request))
        return Response(status=202)


class PasswordResetConfirmView(PasswordResetRequestView):
    @extend_schema(
        operation_id="auth_password_reset_confirm",
        request=ResetConfirmInput,
        responses={204: None, 503: schema.FoundationError, **schema.ERRORS},
    )
    @sensitive_variables()
    def post(self, request):
        require_mail()
        inputs = values(ResetConfirmInput, request)
        reset_password(**inputs, request=request)
        if request.user.pk == inputs["user_id"]:
            logout(request)
        elif request.session.get("pending_login", {}).get("user") == str(inputs["user_id"]):
            request.session.pop("pending_login", None)
        return Response(status=204)
