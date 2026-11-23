import time
from collections.abc import Mapping

from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from rest_framework import serializers, status
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework.views import exception_handler as drf_exception_handler

from .access import permissions_for, require_permission
from .configuration import MODULES, default_configuration
from .models import AuditEvent, ConfigurationRevision, Membership, TenantMembership, WorkReference
from .security import mark_session, security_for
from .services import (
    create_draft,
    create_work_reference,
    current_revision,
    membership_for,
    publish_revision,
)
from .tenancy import authorized_tenant, current_tenant_id, tenant_scope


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
            "fields": (
                response.data
                if isinstance(response.data, dict)
                else {"non_field_errors": response.data}
            )
            if not detail
            else {},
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
            return Response(
                {
                    "authenticated": False,
                    "user": None,
                    "tenants": [],
                    "deployment_mode": settings.ERP_DEPLOYMENT_MODE,
                }
            )
        accounts = (
            TenantMembership.objects.select_related("tenant")
            .filter(
                user=request.user,
                is_active=True,
                tenant__is_active=True,
            )
            .order_by("tenant__name")
        )
        if settings.ERP_DEPLOYMENT_MODE == "standalone":
            accounts = accounts.filter(tenant_id=settings.ERP_STANDALONE_TENANT_ID)
        tenants = []
        for account in accounts:
            with tenant_scope(request.user, account.tenant_id):
                companies = (
                    Membership.objects.select_related("company")
                    .filter(
                        user=request.user,
                        is_active=True,
                        company__is_active=True,
                    )
                    .order_by("company__name")
                )
                tenants.append(
                    {
                        "id": str(account.tenant_id),
                        "name": account.tenant.name,
                        "role": account.role,
                        "companies": [
                            {"id": str(m.company_id), "name": m.company.name, "role": m.role}
                            for m in companies
                        ],
                    }
                )
        return Response(
            {
                "authenticated": True,
                "user": {"email": request.user.email, "name": request.user.get_full_name()},
                "tenants": tenants,
                "deployment_mode": settings.ERP_DEPLOYMENT_MODE,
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
        security = security_for(user)
        request.session.flush()
        if security.confirmed_at:
            request.session["pending_login"] = {
                "user": str(user.pk),
                "hash": user.get_session_auth_hash(),
                "issued": time.time(),
            }
            request.session.set_expiry(300)
            return Response({"authenticated": False, "mfa_required": True})
        login(request, user)
        mark_session(request, security)
        return Response({"authenticated": True, "mfa_required": False})


@method_decorator(csrf_protect, name="dispatch")
class LogoutView(APIView):
    def post(self, request):
        logout(request)
        return Response(status=status.HTTP_204_NO_CONTENT)


class TenantAPIView(APIView):
    def dispatch(self, request, *args, **kwargs):
        kwargs.pop("tenant_id", None)  # Context has been authorized by middleware.
        return super().dispatch(request, *args, **kwargs)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not getattr(request, "tenant", None) or current_tenant_id() != request.tenant.pk:
            raise NotFound("An authorized customer context is required.")
        authorized_tenant(request.user, current_tenant_id())
        company_id = kwargs.get("company_id")
        if company_id and settings.ERP_REQUIRE_ADMIN_MFA:
            member = membership_for(request.user, company_id)
            if member.role == "admin" and not security_for(request.user).confirmed_at:
                error = PermissionDenied(
                    "Set up MFA in Account security before administering a company."
                )
                error.default_code = "mfa_enrollment_required"
                raise error


class BootstrapView(TenantAPIView):
    def get(self, request, company_id):
        member = membership_for(request.user, company_id)
        grants = permissions_for(member)
        revision = current_revision(member.company)
        payload = revision.payload if revision else default_configuration()
        if revision is None:
            payload["modules"] = []
        return Response(
            {
                "tenant": {"id": str(request.tenant.pk), "name": request.tenant.name},
                "company": {
                    "id": str(member.company_id),
                    "name": member.company.name,
                    "currency": member.company.currency,
                    "timezone": member.company.timezone,
                },
                "role": member.role,
                "permissions": {
                    "configure_company": "configuration.read" in grants,
                    "draft_configuration": "configuration.draft" in grants,
                    "publish_configuration": "configuration.publish" in grants,
                    "read_work_reference": "work.read" in grants,
                    "create_work_reference": "work.create" in grants,
                    "read_activity": "audit.read" in grants,
                    "manage_access": "access.manage" in grants,
                    "read_catalog": "catalog.read" in grants,
                    "manage_catalog": "catalog.manage" in grants,
                    "read_partners": "partners.read" in grants,
                    "manage_partners": "partners.manage" in grants,
                    **{
                        key: grant in grants
                        for key, grant in {
                            "issue_orders": "purchasing.order",
                            "receive_orders": "purchasing.receive",
                            "reverse_receipts": "purchasing.reverse",
                            "read_inventory": "inventory.read",
                            "manage_inventory": "inventory.manage",
                            "transfer_stock": "inventory.transfer",
                            "issue_stock": "inventory.issue",
                            "reverse_stock": "inventory.reverse",
                            "return_stock": "purchasing.return",
                            "read_finance": "finance.read",
                            "read_payables": "payables.read",
                            "post_payables": "payables.post",
                            "pay_suppliers": "payables.pay",
                            "reverse_payables": "payables.reverse",
                            "configure_finance": "finance.configure",
                            "manage_accounts": "finance.accounts",
                            "manage_periods": "finance.periods",
                            "draft_journals": "finance.draft",
                            "post_journals": "finance.post",
                            "reverse_journals": "finance.reverse",
                        }.items()
                    },
                    **{
                        f"{verb}_requisitions": f"purchasing.{verb}" in grants
                        for verb in ["read", "create", "manage", "approve", "configure"]
                    },
                },
                "configuration": {
                    "version": revision.version if revision else 0,
                    "payload": payload,
                },
                "module_registry": MODULES,
            }
        )


class ConfigurationView(TenantAPIView):
    def get(self, request, company_id):
        member = require_permission(request.user, company_id, "configuration.read")
        revisions = ConfigurationRevision.objects.filter(company=member.company)[:25]
        return Response({"revisions": [revision_data(revision) for revision in revisions]})

    def post(self, request, company_id):
        require_permission(request.user, company_id, "configuration.draft")
        values = DraftInput(data=request.data)
        values.is_valid(raise_exception=True)
        revision = create_draft(request.user, company_id, **values.validated_data)
        return Response(revision_data(revision), status=status.HTTP_201_CREATED)


class PublishView(TenantAPIView):
    def post(self, request, company_id, revision_id):
        require_permission(request.user, company_id, "configuration.publish")
        revision = publish_revision(request.user, company_id, revision_id)
        return Response(revision_data(revision))


class WorkReferenceView(TenantAPIView):
    def get(self, request, company_id):
        member = require_permission(request.user, company_id, "work.read")
        rows = WorkReference.objects.filter(company=member.company)
        search = request.query_params.get("search", "").strip()[:100]
        if search:
            from django.db.models import Q

            rows = rows.filter(Q(code__icontains=search) | Q(title__icontains=search))
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(rows, request)
        return paginator.get_paginated_response(WorkSerializer(page, many=True).data)

    def post(self, request, company_id):
        require_permission(request.user, company_id, "work.create")
        values = WorkSerializer(data=request.data)
        values.is_valid(raise_exception=True)
        work = create_work_reference(request.user, company_id, **values.validated_data)
        return Response(WorkSerializer(work).data, status=status.HTTP_201_CREATED)


class ActivityView(TenantAPIView):
    def get(self, request, company_id):
        require_permission(request.user, company_id, "audit.read")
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
