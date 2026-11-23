import hashlib
import io
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pyotp
import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection, connections, transaction
from django.http import Http404
from django.test import override_settings
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.test import APIClient

from foundation.access import (
    accept_invitation,
    change_member,
    create_invitation,
    revoke_invitation,
    save_role,
)
from foundation.models import (
    CompanyRole,
    Invitation,
    Membership,
    TenantMembership,
    User,
    UserSecurity,
)
from foundation.security import begin_enrollment, confirm_enrollment, verify_factor
from foundation.services import create_draft, create_work_reference, publish_revision
from foundation.tenancy import _database_scope, tenant_scope

pytestmark = pytest.mark.django_db


def url(company, suffix):
    return f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/{suffix}"


def enroll(user):
    setup = begin_enrollment(user, "test-password-123!")
    security, codes = confirm_enrollment(user, pyotp.TOTP(setup["secret"]).now())
    return setup, security, codes


def test_granular_roles_apply_to_services_api_and_admin(world):
    actor, reader, _, a, b, client = world
    role = save_role(
        actor, a.pk, "Configuration writer", ["configuration.read", "configuration.draft"]
    )
    member = Membership.objects.get(company=a, user=reader)
    change_member(actor, a.pk, member.pk, "member", role.pk, True)
    client.force_login(reader)
    bootstrap = client.get(url(a, "bootstrap/")).json()
    assert bootstrap["permissions"]["draft_configuration"]
    assert not bootstrap["permissions"]["publish_configuration"]
    assert not bootstrap["permissions"]["manage_access"]
    payload = bootstrap["configuration"]["payload"]
    draft = create_draft(reader, a.pk, payload, 1)
    with pytest.raises(PermissionDenied):
        publish_revision(reader, a.pk, draft.pk)
    assert client.post(url(a, f"configuration/{draft.pk}/publish/")).status_code == 403
    assert client.get(url(a, "members/")).status_code == 403
    assert client.get(url(a, "work-references/")).status_code == 403
    assert client.get(url(b, "bootstrap/")).status_code == 404
    save_role(actor, a.pk, role.name, ["work.read", "work.create"], role.pk)
    assert client.get(url(a, "configuration/")).status_code == 403
    assert create_work_reference(reader, a.pk, code="DELEGATED", title="Delegated work")
    change_member(actor, a.pk, member.pk, "member", role.pk, False)
    assert client.get(url(a, "bootstrap/")).status_code == 404


def test_grants_cannot_cross_companies_or_delegate_access_management(world):
    actor, reader, other, a, b, _ = world
    foreign_role = save_role(other, b.pk, "Other role", ["work.read"])
    with pytest.raises(Http404):
        create_invitation(actor, a.pk, "new@example.test", custom_role_id=foreign_role.pk)
    with pytest.raises(ValidationError):
        save_role(actor, a.pk, "Escalation", ["access.manage"])
    member = Membership.objects.get(company=a, user=reader)
    with pytest.raises(Http404):
        change_member(actor, a.pk, member.pk, "member", foreign_role.pk, True)
    admin = Membership.objects.get(company=a, user=actor)
    with pytest.raises(ValidationError):
        change_member(actor, a.pk, admin.pk, "member", None, True)


def test_invitation_token_is_single_use_hashed_and_company_scoped(world):
    actor, _, _, a, _, client = world
    response = client.post(url(a, "invitations/"), {"email": "new@example.test"}, format="json")
    assert response.status_code == 201
    token = response.json()["accept_path"].split(":")[-1]
    invite = Invitation.objects.get(pk=response.json()["id"])
    assert invite.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(client.get(url(a, "invitations/")).json())
    user = accept_invitation(
        AnonymousUser(), a.tenant_id, token, invite.email, "new-strong-pass-281!"
    )
    assert not user.is_staff and not user.is_superuser
    assert TenantMembership.objects.get(user=user, tenant_id=a.tenant_id).role == "member"
    assert list(Membership.objects.filter(user=user).values_list("company_id", flat=True)) == [a.pk]
    with pytest.raises(NotFound):
        accept_invitation(user, a.tenant_id, token, invite.email)


@pytest.mark.parametrize(
    "reason", ["revoked", "expired", "issuer_revoked", "wrong_email", "standalone"]
)
def test_invitation_rejects_invalid_or_revoked_capability(world, reason):
    actor, _, _, a, _, _ = world
    invite, token = create_invitation(actor, a.pk, "new@example.test")
    email = invite.email
    if reason == "revoked":
        revoke_invitation(actor, a.pk, invite.pk)
    elif reason == "expired":
        Invitation.objects.filter(pk=invite.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
    elif reason == "issuer_revoked":
        Membership.objects.filter(company=a, user=actor).update(is_active=False)
    elif reason == "wrong_email":
        email = "different@example.test"
    with override_settings(
        ERP_DEPLOYMENT_MODE="standalone" if reason == "standalone" else "saas",
        ERP_STANDALONE_TENANT_ID=None,
    ):
        with pytest.raises(NotFound):
            accept_invitation(AnonymousUser(), a.tenant_id, token, email, "strong-password-381!")
    assert not User.objects.filter(email=invite.email).exists()


def test_invitation_never_resets_existing_identity_or_revives_revoked_access(world):
    actor, reader, _, a, _, _ = world
    invite, token = create_invitation(actor, a.pk, reader.email, role="admin")
    with pytest.raises(PermissionDenied):
        accept_invitation(
            AnonymousUser(), a.tenant_id, token, reader.email, "replacement-password!"
        )
    assert reader.check_password("test-password-123!")
    Membership.objects.filter(company=a, user=reader).update(is_active=False)
    with pytest.raises(PermissionDenied):
        accept_invitation(reader, a.tenant_id, token, reader.email)
    assert not Membership.objects.get(company=a, user=reader).is_active


def test_mfa_enrollment_encrypts_secret_and_invalidates_other_sessions(world):
    actor, _, _, a, _, client = world
    other = APIClient()
    other.force_login(actor)
    assert (
        client.post("/api/v1/auth/security/", {"password": "wrong"}, format="json").status_code
        == 403
    )
    setup = client.post(
        "/api/v1/auth/security/", {"password": "test-password-123!"}, format="json"
    ).json()
    record = UserSecurity.objects.get(user=actor)
    assert setup["secret"] not in record.pending_secret
    confirmed = client.post(
        "/api/v1/auth/security/confirm/", {"code": pyotp.TOTP(setup["secret"]).now()}, format="json"
    )
    assert confirmed.status_code == 200
    codes = confirmed.json()["recovery_codes"]
    assert len(codes) == 10
    record.refresh_from_db()
    assert setup["secret"] not in record.secret
    assert codes[0] not in str(record.recovery_hashes)
    assert client.get(url(a, "bootstrap/")).status_code == 200
    assert not other.get("/api/v1/session/").json()["authenticated"]
    assert other.get(f"/admin/?tenant={a.tenant_id}").status_code == 302


def test_mfa_login_requires_factor_and_recovery_codes_cannot_replay(world):
    actor, _, _, a, _, _ = world
    setup, security, codes = enroll(actor)
    client = APIClient()
    response = client.post(
        "/api/v1/auth/login/",
        {"email": actor.email, "password": "test-password-123!"},
        format="json",
    )
    assert response.json() == {"authenticated": False, "mfa_required": True}
    assert client.get(url(a, "bootstrap/")).status_code == 403
    assert (
        client.post("/api/v1/auth/mfa/verify/", {"code": codes[0]}, format="json").status_code
        == 200
    )
    assert client.get(url(a, "bootstrap/")).status_code == 200
    with pytest.raises(PermissionDenied):
        verify_factor(actor, codes[0])
    with pytest.raises(PermissionDenied):
        verify_factor(actor, pyotp.TOTP(setup["secret"]).at(security.last_counter * 30))
    disabled = client.post(
        "/api/v1/auth/security/disable/",
        {"password": "test-password-123!", "code": codes[1]},
        format="json",
    )
    assert disabled.status_code == 200
    assert not UserSecurity.objects.get(user=actor).confirmed_at


def test_mfa_account_lockout_survives_new_password_challenge(world):
    actor, _, _, _, _, _ = world
    _, _, codes = enroll(actor)
    for _ in range(5):
        with pytest.raises(PermissionDenied):
            verify_factor(actor, "invalid")
    assert UserSecurity.objects.get(user=actor).locked_until > timezone.now()
    with pytest.raises(PermissionDenied):
        verify_factor(actor, codes[0])
    UserSecurity.objects.filter(user=actor).update(
        locked_until=timezone.now() - timedelta(seconds=1)
    )
    assert verify_factor(actor, codes[0])


@pytest.mark.parametrize("change", ["expiry", "password", "inactive"])
def test_mfa_challenge_expires_and_rechecks_identity(world, change):
    actor, _, _, _, _, _ = world
    _, _, codes = enroll(actor)
    client = APIClient()
    client.post(
        "/api/v1/auth/login/",
        {"email": actor.email, "password": "test-password-123!"},
        format="json",
    )
    if change == "expiry":
        session = client.session
        pending = session["pending_login"]
        pending["issued"] = time.time() - 301
        session["pending_login"] = pending
        session.save()
    elif change == "password":
        actor.set_password("changed-password-183!")
        actor.save()
    else:
        User.objects.filter(pk=actor.pk).update(is_active=False)
    assert (
        client.post("/api/v1/auth/mfa/verify/", {"code": codes[0]}, format="json").status_code
        == 403
    )


def test_required_mfa_covers_api_and_native_admin_login(world):
    _, _, _, a, _, client = world
    with override_settings(ERP_REQUIRE_ADMIN_MFA=True):
        response = client.get(url(a, "bootstrap/"))
        assert response.status_code == 403
        assert response.json()["code"] == "mfa_enrollment_required"
        assert client.get("/admin/")["Location"] == "/security"
    assert client.get("/admin/login/")["Location"] == "/login"


def test_sensitive_endpoints_require_csrf_and_do_not_cache(world):
    actor, _, _, a, _, _ = world
    client = APIClient(enforce_csrf_checks=True)
    client.force_login(actor)
    assert (
        client.post("/api/v1/auth/security/", {"password": "test-password-123!"}).status_code == 403
    )
    assert client.post(url(a, "invitations/"), {"email": "new@example.test"}).status_code == 403
    assert client.post("/api/v1/auth/invitations/accept/", {}).status_code == 403
    assert client.get("/api/v1/auth/security/")["Cache-Control"] == "no-store"


def test_admin_role_form_uses_grants_and_cannot_remove_last_administrator(world):
    actor, _, _, a, _, client = world
    response = client.post(
        f"/admin/foundation/companyrole/add/?tenant={a.tenant_id}",
        {
            "company": str(a.pk),
            "name": "Admin-created role",
            "permissions": ["work.read"],
            "_save": "Save",
        },
    )
    assert response.status_code == 302
    assert CompanyRole.objects.get(name="Admin-created role").permissions == ["work.read"]
    member = Membership.objects.get(user=actor, company=a)
    response = client.post(
        f"/admin/foundation/membership/{member.pk}/change/?tenant={a.tenant_id}",
        {"role": "member", "is_active": "on", "_save": "Save"},
    )
    assert response.status_code == 302
    member.refresh_from_db()
    assert member.role == "admin" and member.is_active


def test_operator_provisions_initial_company_and_admin_without_global_role_grants(world):
    actor, reader, _, a, _, _ = world
    actor.is_superuser = True
    actor.save()
    output = io.StringIO()
    call_command(
        "provision_company",
        tenant=str(a.tenant_id),
        operator_email=actor.email,
        admin_email=reader.email,
        name="Provisioned",
        slug="provisioned",
        stdout=output,
    )
    member = Membership.objects.get(company__slug="provisioned", user=reader)
    assert member.role == "admin" and member.is_active
    reader.refresh_from_db()
    assert not reader.is_staff and not reader.is_superuser
    assert APIClient().get("/api/v1/auth/mfa/verify/").status_code == 405


@pytest.mark.django_db(transaction=True)
def test_postgres_new_owned_models_and_role_relationships_are_protected(world, runtime_role):
    actor, reader, other, a, b, _ = world
    role = save_role(actor, a.pk, "Reader", ["work.read"])
    foreign = save_role(other, b.pk, "Other", ["work.read"])
    invitation, token = create_invitation(actor, a.pk, "new@example.test", custom_role_id=role.pk)
    with runtime_role():
        with _database_scope(None):
            assert CompanyRole.all_objects.count() == 0
            assert Invitation.all_objects.count() == 0
        with tenant_scope(actor, a.tenant_id):
            assert Invitation.all_objects.get().pk == invitation.pk
            with pytest.raises(IntegrityError), transaction.atomic():
                Membership.objects.filter(user=reader, company=a).update(custom_role_id=foreign.pk)
        # Capability-based acceptance also works under the actual restricted runtime role.
        user = accept_invitation(
            AnonymousUser(), a.tenant_id, token, invitation.email, "new-strong-pass-871!"
        )
        assert user.email == invitation.email


@pytest.mark.django_db(transaction=True)
def test_postgres_invitation_and_recovery_code_are_consumed_once(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row-lock concurrency verification runs in CI.")
    actor, _, _, a, _, _ = world
    invitation, token = create_invitation(actor, a.pk, "race@example.test")
    _, _, codes = enroll(actor)

    def race_invitation(barrier):
        connections.close_all()
        try:
            barrier.wait(timeout=10)
            accept_invitation(
                AnonymousUser(), a.tenant_id, token, invitation.email, "strong-password-189!"
            )
            return True
        except NotFound:
            return False
        finally:
            connections.close_all()

    def race_factor(barrier):
        connections.close_all()
        try:
            barrier.wait(timeout=10)
            verify_factor(actor, codes[0])
            return True
        except PermissionDenied:
            return False
        finally:
            connections.close_all()

    for target in [race_invitation, race_factor]:
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(target, [barrier, barrier]))
        assert sorted(results) == [False, True]


def test_replacing_recovery_codes_requires_fresh_totp_and_revokes_old_credentials(
    world, monkeypatch
):
    actor, _, _, company, _, client = world
    password = "test-password-123!"
    initial = client.post("/api/v1/auth/security/", {"password": password}, format="json").json()
    totp = pyotp.TOTP(initial["secret"])
    old = client.post("/api/v1/auth/security/confirm/", {"code": totp.now()}, format="json").json()[
        "recovery_codes"
    ]
    other = APIClient()
    other.post("/api/v1/auth/login/", {"email": actor.email, "password": password}, format="json")
    assert (
        other.post("/api/v1/auth/mfa/verify/", {"code": old[0]}, format="json").status_code == 200
    )
    endpoint = "/api/v1/auth/security/recovery-codes/"
    assert (
        client.post(endpoint, {"password": password, "code": old[1]}, format="json").status_code
        == 403
    )
    expiry = client.session["_session_expiry"]
    now = __import__("time").time()
    monkeypatch.setattr("foundation.security.time.time", lambda: now + 30)
    result = client.post(endpoint, {"password": password, "code": totp.at(now + 30)}, format="json")
    assert result.status_code == 200, result.data
    assert result["Cache-Control"] == "no-store"
    codes = result.json()["recovery_codes"]
    assert len(set(codes)) == 10 and set(codes).isdisjoint(old)
    security = UserSecurity.objects.get(user=actor)
    assert security.confirmed_at and codes[0] not in str(security.recovery_hashes)
    assert not other.get("/api/v1/session/").json()["authenticated"]
    assert client.get(url(company, "bootstrap/")).status_code == 200
    assert client.session["_session_expiry"] == expiry
    with pytest.raises(PermissionDenied):
        verify_factor(actor, old[1])
    assert verify_factor(actor, codes[0])


def test_password_change_enforces_credentials_policy_and_csrf(world):
    actor, _, _, company, _, client = world
    endpoint = "/api/v1/auth/security/password/"
    payload = {"password": "test-password-123!", "new_password": "mangrove-saffron-831!"}
    csrf = APIClient(enforce_csrf_checks=True)
    csrf.force_login(actor)
    assert csrf.post(endpoint, payload, format="json").status_code == 403
    assert client.post(endpoint, {**payload, "password": "wrong"}, format="json").status_code == 403
    weak = client.post(endpoint, {**payload, "new_password": "123456789"}, format="json")
    assert weak.status_code == 400 and weak.data["fields"]["new_password"]
    assert client.post(endpoint, payload, format="json").status_code == 204
    actor.refresh_from_db()
    assert actor.check_password(payload["new_password"])
    assert client.get(url(company, "bootstrap/")).status_code == 200
    assert client.get("/admin/password_change/")["Location"] == "/security"


def test_enrolled_password_change_requires_fresh_factor_and_revokes_other_sessions(
    world, monkeypatch
):
    actor, _, _, company, _, client = world
    password = "test-password-123!"
    setup = client.post("/api/v1/auth/security/", {"password": password}, format="json").json()
    totp = pyotp.TOTP(setup["secret"])
    current = totp.now()
    codes = client.post("/api/v1/auth/security/confirm/", {"code": current}, format="json").json()[
        "recovery_codes"
    ]
    other = APIClient()
    login = "/api/v1/auth/login/"
    verify = "/api/v1/auth/mfa/verify/"
    details = {"email": actor.email, "password": password}
    other.post(login, details, format="json")
    assert other.post(verify, {"code": codes[0]}, format="json").status_code == 200
    pending = APIClient()
    pending.post(login, details, format="json")
    expiry = client.session["_session_expiry"]
    old_session_key = client.session.session_key
    payload = {"password": password, "new_password": "mangrove-saffron-831!"}
    endpoint = "/api/v1/auth/security/password/"
    for code in ("", current, codes[1]):
        assert client.post(endpoint, {**payload, "code": code}, format="json").status_code == 403
    assert other.get("/api/v1/session/").json()["authenticated"]
    future = time.time() + 30
    monkeypatch.setattr("foundation.security.time.time", lambda: future)
    result = client.post(endpoint, {**payload, "code": totp.at(future)}, format="json")
    assert result.status_code == 204 and result["Cache-Control"] == "no-store"
    assert client.session.session_key != old_session_key
    assert client.session["_session_expiry"] == expiry
    assert client.get(url(company, "bootstrap/")).status_code == 200
    assert not other.get("/api/v1/session/").json()["authenticated"]
    assert pending.post(verify, {"code": codes[1]}, format="json").status_code == 403
    assert UserSecurity.objects.get(user=actor).confirmed_at
    assert verify_factor(actor, codes[1])
