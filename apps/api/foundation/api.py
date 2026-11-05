from collections.abc import Mapping

from django.contrib.auth import authenticate, login, logout
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from rest_framework import serializers, status
from rest_framework.exceptions import NotAuthenticated, PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework.views import exception_handler as drf_exception_handler

from .configuration import MODULES, default_configuration
from .models import AuditEvent, ConfigurationRevision, Membership, WorkReference
from .services import (
    create_draft,
    create_work_reference,
    current_revision,
    membership_for,
    publish_revision,
)


def exception_handler(exc, context):
    if isinstance(exc, DjangoValidationError):
        exc = serializers.ValidationError(
            exc.message_dict if hasattr(exc, "message_dict") else exc.messages,
        )
    response = drf_exception_handler(exc, context)
    if response is not None:
        code = getattr(exc, "default_code", "request_failed")
        if isinstance(exc, NotAuthenticated):
            code = "authentication_required"
        detail = response.data.get("detail") if isinstance(response.data, dict) else None
        response.data = {
            "code": code,
            "detail": str(detail) if detail else "Check the submitted values.",
            "fields": response.data if not detail else {},
        }
    return response


class StrictInput:
    def to_internal_value(self, data):
        if not isinstance(data, Mapping):
            return super().to_internal_value(data)
        unknown = set(data) - set(self.fields)
        if unknown:
            raise serializers.ValidationError({key: "Unsupported field." for key in unknown})
        return super().to_internal_value(data)


class LoginInput(StrictInput, serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(trim_whitespace=False, max_length=256)


class DraftInput(StrictInput, serializers.Serializer):
    base_version = serializers.IntegerField(min_value=0)
    payload = serializers.JSONField()


class WorkSerializer(StrictInput, serializers.ModelSerializer):
    class Meta:
        model = WorkReference
        fields = ["id", "code", "title", "description", "created_at"]
        read_only_fields = ["id", "created_at"]


def revision_data(revision):
    if revision is None:
        return None
    return {
        "id": str(revision.pk),
        "version": revision.version,
        "base_version": revision.base_version,
        "status": revision.status,
        "payload": revision.payload,
        "created_at": revision.created_at,
        "published_at": revision.published_at,
    }


@method_decorator(ensure_csrf_cookie, name="dispatch")
class SessionView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        if not request.user.is_authenticated:
            return Response({"authenticated": False, "user": None, "companies": []})
        memberships = (
            Membership.objects.select_related("company")
            .filter(
                user=request.user,
                is_active=True,
                company__is_active=True,
            )
            .order_by("company__name")
        )
        return Response(
            {
                "authenticated": True,
                "user": {"email": request.user.email, "name": request.user.get_full_name()},
                "companies": [
                    {
                        "id": str(m.company_id),
                        "name": m.company.name,
                        "role": m.role,
                    }
                    for m in memberships
                ],
            }
        )


@method_decorator(csrf_protect, name="dispatch")
class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    def post(self, request):
        values = LoginInput(data=request.data)
        values.is_valid(raise_exception=True)
        user = authenticate(
            request,
            email=values.validated_data["email"].lower(),
            password=values.validated_data["password"],
        )
        if user is None:
            raise PermissionDenied("Email or password is incorrect.")
        login(request, user)
        return Response({"authenticated": True})


@method_decorator(csrf_protect, name="dispatch")
class LogoutView(APIView):
    def post(self, request):
        logout(request)
        return Response(status=status.HTTP_204_NO_CONTENT)


class BootstrapView(APIView):
    def get(self, request, company_id):
        member = membership_for(request.user, company_id)
        revision = current_revision(member.company)
        payload = revision.payload if revision else default_configuration()
        if revision is None:
            payload["modules"] = []
        return Response(
            {
                "company": {
                    "id": str(member.company_id),
                    "name": member.company.name,
                    "currency": member.company.currency,
                    "timezone": member.company.timezone,
                },
                "role": member.role,
                "permissions": {
                    "configure_company": member.role == Membership.Role.ADMIN,
                    "create_work_reference": member.role == Membership.Role.ADMIN,
                },
                "configuration": {
                    "version": revision.version if revision else 0,
                    "payload": payload,
                },
                "module_registry": MODULES,
            }
        )


class ConfigurationView(APIView):
    def get(self, request, company_id):
        member = membership_for(request.user, company_id, admin=True)
        revisions = ConfigurationRevision.objects.filter(company=member.company)[:25]
        return Response({"revisions": [revision_data(revision) for revision in revisions]})

    def post(self, request, company_id):
        membership_for(request.user, company_id, admin=True)
        values = DraftInput(data=request.data)
        values.is_valid(raise_exception=True)
        revision = create_draft(request.user, company_id, **values.validated_data)
        return Response(revision_data(revision), status=status.HTTP_201_CREATED)


class PublishView(APIView):
    def post(self, request, company_id, revision_id):
        membership_for(request.user, company_id, admin=True)
        revision = publish_revision(request.user, company_id, revision_id)
        return Response(revision_data(revision))


class WorkReferenceView(APIView):
    def get(self, request, company_id):
        member = membership_for(request.user, company_id)
        rows = WorkReference.objects.filter(company=member.company)
        search = request.query_params.get("search", "").strip()[:100]
        if search:
            from django.db.models import Q

            rows = rows.filter(Q(code__icontains=search) | Q(title__icontains=search))
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(rows, request)
        return paginator.get_paginated_response(WorkSerializer(page, many=True).data)

    def post(self, request, company_id):
        membership_for(request.user, company_id, admin=True)
        values = WorkSerializer(data=request.data)
        values.is_valid(raise_exception=True)
        work = create_work_reference(request.user, company_id, **values.validated_data)
        return Response(WorkSerializer(work).data, status=status.HTTP_201_CREATED)


class ActivityView(APIView):
    def get(self, request, company_id):
        membership_for(request.user, company_id, admin=True)
        rows = AuditEvent.objects.filter(company_id=company_id).select_related("actor")
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(rows, request)
        return paginator.get_paginated_response(
            [
                {
                    "id": event.pk,
                    "action": event.action,
                    "actor": event.actor.email,
                    "metadata": event.metadata,
                    "occurred_at": event.occurred_at,
                }
                for event in page
            ]
        )
