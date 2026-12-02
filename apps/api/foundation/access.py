"""Company authorization and invitation mutations shared by API and admin."""

import hashlib
import secrets
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import NotFound, PermissionDenied, Throttled

from .account_events import record_account_event
from .mail import claim_email_slot, send_link
from .models import (
    AccountEvent,
    Company,
    CompanyRole,
    Invitation,
    Membership,
    TenantMembership,
    User,
)
from .tenancy import _database_scope, authorized_tenant, current_tenant_id, runtime_role_is_safe

PERMISSIONS = {
    "sales.read": "Read sales orders",
    "orders.export": "Export sales and purchase orders",
    "sales.order": "Confirm sales orders",
    "sales.cancel": "Cancel sales orders",
    "sales.fulfill": "Post sales fulfillment",
    "sales.reserve": "Reserve and release sales stock",
    "sales.reverse": "Reverse sales fulfillment",
    "payables.read": "Read supplier bills and payments",
    "payables.post": "Post supplier bills and credit notes",
    "payables.post_unmatched": "Post unmatched supplier bills",
    "payables.opening": "Import supplier opening balances",
    "payables.pay": "Record supplier payments",
    "payables.refund": "Record refunds received from suppliers",
    "payables.apply_credit": "Apply supplier credits to bills",
    "payables.service_credit": "Post supplier service credits",
    "payables.reverse": "Reverse supplier accounting documents",
    "receivables.read": "Read customer accounting",
    "receivables.import_opening": "Import customer opening balances",
    "receivables.invoice": "Post customer invoices",
    "receivables.collect": "Record customer collections",
    "receivables.return": "Restock customer returns and post credit notes",
    "receivables.refund": "Record customer refunds",
    "receivables.apply_credit": "Apply customer credits to invoices",
    "receivables.service_credit": "Post customer service credits",
    "receivables.reverse": "Reverse customer accounting documents",
    "finance.read": "Read ledger and reports",
    "finance.reconcile": "Reconcile bank statements",
    "finance.export": "Export finance reports and documents",
    "finance.configure": "Configure ledger policy",
    "finance.accounts": "Maintain chart of accounts",
    "finance.periods": "Maintain and close accounting periods",
    "finance.draft": "Prepare company journal drafts",
    "finance.post": "Post balanced journal entries",
    "finance.reverse": "Reverse posted journals",
    "inventory.transfer": "Transfer stock between warehouses",
    "inventory.issue": "Issue stock for company use",
    "inventory.opening": "Post opening stock",
    "inventory.count": "Post stock count adjustments",
    "inventory.reverse": "Reverse stock documents",
    "purchasing.return": "Return received stock to suppliers",
    "purchasing.order": "Issue purchase orders",
    "purchasing.receive": "Post purchase receipts",
    "purchasing.reverse": "Reverse purchase receipts",
    "inventory.read": "Read warehouses and stock ledger",
    "inventory.manage": "Maintain warehouses",
    "inventory.export": "Export stock balances",
    "purchasing.read": "Read purchasing documents",
    "purchasing.create": "Create and submit own requisitions",
    "purchasing.manage": "Manage company requisition drafts and cancellations",
    "purchasing.approve": "Approve or reject independent requisitions",
    "purchasing.configure": "Configure requisition approval policy",
    "catalog.read": "Read items and units",
    "catalog.export": "Export units and items as CSV",
    "catalog.import": "Import units and items from CSV",
    "catalog.manage": "Maintain items and units",
    "partners.read": "Read customers and suppliers",
    "partners.export": "Export business partners as CSV",
    "partners.import": "Import business partners from CSV",
    "partners.manage": "Maintain customers and suppliers",
    "configuration.read": "Read configuration history",
    "configuration.draft": "Create configuration drafts",
    "configuration.publish": "Publish configuration",
    "work.read": "Read work references",
    "work.create": "Create work references",
    "audit.read": "Read company activity",
}


def permissions_for(member):
    if member.role == Membership.Role.ADMIN:
        return set(PERMISSIONS) | {"access.manage"}
    if member.custom_role_id:
        role = member.custom_role
        if role.company_id != member.company_id or role.tenant_id != member.tenant_id:
            return set()
        return set(role.permissions) & set(PERMISSIONS)
    return {"work.read"}


def require_permission(actor, company_id, permission):
    from .services import membership_for

    member = membership_for(actor, company_id)
    if permission not in permissions_for(member):
        raise PermissionDenied("Your company role does not allow this action.")
    if settings.ERP_REQUIRE_ADMIN_MFA and permission in {
        "access.manage",
        "finance.configure",
        "finance.reconcile",
        "finance.export",
        "inventory.export",
        "orders.export",
        "catalog.export",
        "catalog.import",
        "partners.export",
        "partners.import",
        "sales.order",
        "sales.cancel",
        "sales.fulfill",
        "sales.reserve",
        "sales.reverse",
        "payables.post",
        "payables.post_unmatched",
        "payables.opening",
        "payables.pay",
        "payables.refund",
        "payables.apply_credit",
        "payables.service_credit",
        "payables.reverse",
        "receivables.import_opening",
        "receivables.invoice",
        "receivables.collect",
        "receivables.return",
        "receivables.refund",
        "receivables.apply_credit",
        "receivables.service_credit",
        "receivables.reverse",
        "finance.accounts",
        "finance.periods",
        "finance.post",
        "finance.reverse",
        "configuration.publish",
        "purchasing.configure",
        "purchasing.approve",
        "purchasing.order",
        "purchasing.reverse",
        "purchasing.return",
        "inventory.transfer",
        "inventory.issue",
        "inventory.opening",
        "inventory.count",
        "inventory.reverse",
    }:
        from .security import security_for

        if not security_for(actor).confirmed_at:
            error = PermissionDenied(
                "Set up MFA in Account security before this privileged action."
            )
            error.default_code = "mfa_enrollment_required"
            raise error
    return member


def validate_grant(company_id, role, custom_role_id):
    if role not in Membership.Role.values:
        raise ValidationError("Unknown company role.")
    if role == "admin" and custom_role_id:
        raise ValidationError("Administrators use the built-in full-access role.")
    if custom_role_id:
        return get_object_or_404(CompanyRole.objects, pk=custom_role_id, company_id=company_id)
    return None


@transaction.atomic
def save_role(actor, company_id, name, permissions, role_id=None):
    from .services import audit

    require_permission(actor, company_id, "access.manage")
    company = get_object_or_404(Company.objects.select_for_update(), pk=company_id)
    require_permission(actor, company_id, "access.manage")
    if not isinstance(permissions, list) or any(
        not isinstance(p, str) or p not in PERMISSIONS for p in permissions
    ):
        raise ValidationError("Select only supported action permissions.")
    role = (
        get_object_or_404(CompanyRole.objects, pk=role_id, company=company)
        if role_id
        else CompanyRole(company=company, tenant_id=current_tenant_id())
    )
    role.name = name.strip()
    role.permissions = sorted(set(permissions))
    role.full_clean()
    role.save()
    audit(company, actor, "access.role_saved", role, permissions=role.permissions)
    return role


@transaction.atomic
def change_member(actor, company_id, member_id, role, custom_role_id, is_active):
    from .services import audit

    require_permission(actor, company_id, "access.manage")
    company = get_object_or_404(Company.objects.select_for_update(), pk=company_id)
    require_permission(actor, company_id, "access.manage")
    member = get_object_or_404(Membership.objects, pk=member_id, company=company)
    custom_role = validate_grant(company_id, role, custom_role_id)
    if member.role == "admin" and member.is_active and (role != "admin" or not is_active):
        remaining = Membership.objects.filter(
            company=company,
            role="admin",
            is_active=True,
            user__is_active=True,
            user__tenantmembership__tenant_id=current_tenant_id(),
            user__tenantmembership__is_active=True,
        ).exclude(pk=member.pk)
        if not remaining.exists():
            raise ValidationError("Keep at least one active company administrator.")
    member.role, member.custom_role, member.is_active = role, custom_role, is_active
    member.save(update_fields=["role", "custom_role", "is_active"])
    audit(company, actor, "access.member_changed", member, role=role, is_active=is_active)
    return member


@transaction.atomic
def create_invitation(actor, company_id, email, role="member", custom_role_id=None):
    from .services import audit

    require_permission(actor, company_id, "access.manage")
    company = get_object_or_404(Company.objects.select_for_update(), pk=company_id)
    require_permission(actor, company_id, "access.manage")
    custom_role = validate_grant(company_id, role, custom_role_id)
    token = secrets.token_urlsafe(32)
    invitation = Invitation.objects.create(
        company=company,
        email=email.strip().lower(),
        role=role,
        custom_role=custom_role,
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
        created_by=actor,
        expires_at=timezone.now() + timedelta(days=3),
    )
    audit(company, actor, "access.invited", invitation, role=role)
    return invitation, token


def invitation_path(invitation, token):
    return f"/invite#{invitation.tenant_id}:{token}"


@sensitive_variables()
def email_invitation(actor, company_id, invitation_id, token):
    member = require_permission(actor, company_id, "access.manage")
    invitation = get_object_or_404(
        Invitation.objects.select_related("created_by"),
        pk=invitation_id,
        company_id=company_id,
        accepted_at__isnull=True,
        revoked_at__isnull=True,
        expires_at__gt=timezone.now(),
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
    )
    require_permission(invitation.created_by, company_id, "access.manage")
    if not claim_email_slot("tessuvra.invitation_email", str(invitation.pk), minutes=1):
        raise Throttled(detail="Wait a minute before emailing this invitation again.")
    return send_link(
        invitation.email,
        "Your Tessuvra company invitation",
        f"You are invited to join {member.company.name} in Tessuvra.",
        invitation_path(invitation, token),
        "Open this link before the invitation expires. It works once.",
    )


@transaction.atomic
def revoke_invitation(actor, company_id, invitation_id):
    from .services import audit

    require_permission(actor, company_id, "access.manage")
    company = get_object_or_404(Company.objects.select_for_update(), pk=company_id)
    require_permission(actor, company_id, "access.manage")
    invitation = get_object_or_404(Invitation.objects, pk=invitation_id, company_id=company_id)
    if not invitation.accepted_at and not invitation.revoked_at:
        invitation.revoked_at = timezone.now()
        invitation.save(update_fields=["revoked_at"])
        audit(company, actor, "access.invitation_revoked", invitation)


def accept_invitation(actor, tenant_id, token, email, password="", request=None):
    """The sole capability-based scope: verify a 256-bit invitation before granting access.

    Never authenticates an existing identity, resets a password, or revives revoked access.
    """
    from .services import audit

    invalid = "Invitation is unavailable. Ask your administrator for a new link."
    try:
        tenant_id = UUID(str(tenant_id))
    except (ValueError, TypeError):
        raise NotFound(invalid) from None
    if (
        settings.ERP_DEPLOYMENT_MODE == "standalone"
        and tenant_id != settings.ERP_STANDALONE_TENANT_ID
    ):
        raise NotFound(invalid)
    if settings.ERP_ENFORCE_RUNTIME_ROLE and not runtime_role_is_safe():
        raise ImproperlyConfigured("Use the protected PostgreSQL runtime role.")
    with _database_scope(tenant_id):
        invitation = Invitation.objects.filter(
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            email=email.lower(),
            accepted_at__isnull=True,
            revoked_at__isnull=True,
            expires_at__gt=timezone.now(),
            tenant__is_active=True,
            company__is_active=True,
        ).first()
        if invitation is None:
            raise NotFound(invalid)
        # All access mutations serialize on the company, then re-read invitation state.
        company = Company.objects.select_for_update().get(pk=invitation.company_id)
        invitation.refresh_from_db()
        if (
            invitation.accepted_at
            or invitation.revoked_at
            or invitation.expires_at <= timezone.now()
        ):
            raise NotFound(invalid)
        issuer = invitation.created_by
        try:
            authorized_tenant(issuer, tenant_id)
            require_permission(issuer, company.pk, "access.manage")
        except (NotFound, PermissionDenied):
            raise NotFound(invalid) from None
        user = User.objects.filter(email__iexact=invitation.email).first()
        if user:
            if not actor.is_authenticated or actor.pk != user.pk or not user.is_active:
                raise PermissionDenied("Sign in as the invited email before accepting this link.")
        else:
            if actor.is_authenticated:
                raise PermissionDenied("Sign out before creating the invited account.")
            user = User(email=invitation.email)
            validate_password(password, user)
            user, created = User.objects.get_or_create(
                email=invitation.email, defaults={"password": make_password(password)}
            )
            if not created:
                raise PermissionDenied("Sign in as the invited email before accepting this link.")
        account, _ = TenantMembership.objects.get_or_create(tenant_id=tenant_id, user=user)
        if not account.is_active:
            raise NotFound(invalid)
        # Invitation acceptance cannot overwrite an existing membership/grant/revocation.
        if Membership.objects.filter(user=user, company=company).exists():
            raise PermissionDenied(
                "Company access already exists. Ask an administrator to update it."
            )
        validate_grant(company.pk, invitation.role, invitation.custom_role_id)
        Membership.objects.create(
            company=company, user=user, role=invitation.role, custom_role=invitation.custom_role
        )
        invitation.accepted_at = timezone.now()
        invitation.save(update_fields=["accepted_at"])
        audit(company, user, "access.invitation_accepted", invitation)
        record_account_event(user, AccountEvent.Kind.INVITATION_ACCEPTED, request)
        return user
