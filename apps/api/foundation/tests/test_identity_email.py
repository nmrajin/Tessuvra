import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from urllib.parse import urlsplit

import pytest
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection, connections
from django.utils import timezone
from rest_framework.test import APIClient

from foundation.models import PasswordResetRequest, TenantMembership
from foundation.password_reset import tokens
from foundation.security import cipher, security_for

pytestmark = pytest.mark.django_db
AUTH = "/api/v1/auth/"
REQUEST = AUTH + "password-reset/request/"
CONFIRM = AUTH + "password-reset/confirm/"
PASSWORD = "test-password-123!"
NEXT_PASSWORD = "salmon-bureau-window-384!"
ORIGIN = "https://tessuvra.example.test"


@pytest.fixture
def configured_mail(settings):
    settings.EMAIL_HOST = "smtp.example.test"
    settings.ERP_PUBLIC_ORIGIN = ORIGIN
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.DEFAULT_FROM_EMAIL = "tessuvra@example.test"
    cache.clear()
    yield
    cache.clear()


def body(user, token):
    return {"user_id": str(user.pk), "token": token, "new_password": NEXT_PASSWORD}


def test_reset_queue_is_uniform_and_links_use_configured_origin(world, configured_mail):
    owner, reader, other, *_ = world
    other.is_active = False
    other.save(update_fields=["is_active"])
    reader.set_unusable_password()
    reader.save(update_fields=["password"])
    client = APIClient()
    for email in (owner.email.upper(), "no-record@example.test", reader.email, other.email):
        response = client.post(REQUEST, {"email": email}, format="json", HTTP_HOST="testserver")
        assert response.status_code == 202 and response.content == b""
    assert client.post(REQUEST, {"email": owner.email}, format="json").status_code == 202
    assert PasswordResetRequest.objects.count() == 4
    assert all(
        "example.test" not in row.encrypted_email for row in PasswordResetRequest.objects.all()
    )
    assert mail.outbox == []

    call_command("deliver_password_resets")
    assert PasswordResetRequest.objects.count() == 0
    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.to == [owner.email]
    link = re.search(r"https://\S+", message.body).group()
    href = urlsplit(link)
    assert href.netloc == urlsplit(ORIGIN).netloc
    assert href.path == "/reset-password" and not href.query
    user_id, token = href.fragment.split(":")
    assert user_id == str(owner.pk) and tokens.check_token(owner, token)


def test_reset_preserves_mfa_and_invalidates_sessions_and_pending_login(world, configured_mail):
    owner = world[0]
    session = APIClient()
    assert (
        session.post(AUTH + "login/", {"email": owner.email, "password": PASSWORD}).status_code
        == 200
    )
    security = security_for(owner)
    security.confirmed_at = timezone.now()
    security.secret = cipher().encrypt(b"FAKESYNTHETICSECRET").decode()
    security.pending_secret = "pending"
    security.pending_expires_at = timezone.now() + timedelta(minutes=5)
    security.recovery_hashes = ["preserved-hash"]
    security.save()
    # Simulate the existing session having completed MFA before password recovery.
    session_state = session.session
    session_state["security_version"] = security.version
    session_state["mfa_verified"] = True
    session_state.save()
    assert session.get("/api/v1/session/").data["authenticated"] is True

    pending = APIClient()
    assert pending.post(AUTH + "login/", {"email": owner.email, "password": PASSWORD}).data[
        "mfa_required"
    ]
    owner.refresh_from_db()
    token = tokens.make_token(owner)
    client = APIClient(enforce_csrf_checks=True)
    assert client.post(CONFIRM, body(owner, token), format="json").status_code == 403
    client.get("/api/v1/session/")
    csrf = client.cookies["csrftoken"].value
    assert (
        client.post(
            CONFIRM,
            {**body(owner, token), "new_password": "12345678"},
            format="json",
            HTTP_X_CSRFTOKEN=csrf,
        ).status_code
        == 400
    )
    assert (
        client.post(CONFIRM, body(owner, token), format="json", HTTP_X_CSRFTOKEN=csrf).status_code
        == 204
    )
    assert (
        client.post(CONFIRM, body(owner, token), format="json", HTTP_X_CSRFTOKEN=csrf).status_code
        == 400
    )
    owner.refresh_from_db()
    security.refresh_from_db()
    assert owner.check_password(NEXT_PASSWORD) and not owner.check_password(PASSWORD)
    assert (
        security.confirmed_at and security.secret and security.recovery_hashes == ["preserved-hash"]
    )
    assert security.pending_secret == "" and security.pending_expires_at is None
    assert security.version == 1
    assert session.get("/api/v1/session/").data["authenticated"] is False
    assert pending.post(AUTH + "mfa/verify/", {"code": "123456"}).status_code == 403
    assert pending.post(AUTH + "login/", {"email": owner.email, "password": NEXT_PASSWORD}).data[
        "mfa_required"
    ]


def test_reset_expiry_and_deployment_are_enforced(world, configured_mail, settings, monkeypatch):
    owner, reader, _, company, *_ = world
    issued = tokens._now()
    hosted_token = tokens.make_token(owner)
    monkeypatch.setattr(tokens, "_now", lambda: issued + timedelta(minutes=31))
    client = APIClient()
    assert client.post(CONFIRM, body(owner, hosted_token), format="json").status_code == 400

    monkeypatch.setattr(tokens, "_now", lambda: issued)
    client.post(REQUEST, {"email": owner.email}, format="json")
    settings.ERP_DEPLOYMENT_MODE = "standalone"
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    TenantMembership.objects.filter(user=reader, tenant_id=company.tenant_id).update(
        is_active=False
    )
    assert client.post(CONFIRM, body(owner, hosted_token), format="json").status_code == 400
    assert client.post(REQUEST, {"email": reader.email}, format="json").status_code == 202
    assert client.post(REQUEST, {"email": owner.email}, format="json").status_code == 202
    call_command("deliver_password_resets")
    assert list(PasswordResetRequest.objects.values_list("deployment", flat=True)) == ["saas"]
    assert len(mail.outbox) == 1 and mail.outbox[0].to == [owner.email]
    standalone_token = mail.outbox[0].body.split("#", 1)[1].split(":", 1)[1].splitlines()[0]
    assert client.post(CONFIRM, body(owner, standalone_token), format="json").status_code == 204


@pytest.mark.django_db(transaction=True)
def test_reset_worker_retries_and_cleans_stale_jobs_under_runtime_role(
    world, configured_mail, runtime_role, monkeypatch
):
    owner = world[0]
    assert APIClient().post(REQUEST, {"email": owner.email}, format="json").status_code == 202
    sent = []
    monkeypatch.setattr(
        "foundation.password_reset.send_link", lambda *args: sent.append(args) or False
    )
    with runtime_role():
        call_command("deliver_password_resets")
        assert PasswordResetRequest.objects.get().attempts == 1
        call_command("deliver_password_resets")
        assert len(sent) == 1
        PasswordResetRequest.objects.update(due_at=timezone.now())
        call_command("deliver_password_resets")
        assert PasswordResetRequest.objects.get().attempts == 2
        PasswordResetRequest.objects.update(due_at=timezone.now())
        call_command("deliver_password_resets")
        assert PasswordResetRequest.objects.count() == 0 and len(sent) == 3
        PasswordResetRequest.objects.create(
            deployment="saas", due_at=timezone.now(), encrypted_email=""
        )
        PasswordResetRequest.objects.update(created_at=timezone.now() - timedelta(minutes=16))
        call_command("deliver_password_resets")
        assert PasswordResetRequest.objects.count() == 0 and len(sent) == 3


@pytest.mark.django_db(transaction=True)
def test_concurrent_reset_link_consumption_changes_password_once(world, configured_mail):
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent reset verification requires PostgreSQL.")
    user = world[0]
    token = tokens.make_token(user)
    payload = body(user, token)
    start = Barrier(2)

    def complete():
        try:
            start.wait(timeout=10)
            return APIClient().post(CONFIRM, payload, format="json").status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = [executor.submit(complete) for _ in range(2)]
        assert sorted([first.result(timeout=15), second.result(timeout=15)]) == [204, 400]
    user.refresh_from_db()
    assert user.check_password(NEXT_PASSWORD)
    assert security_for(user).version == 1


def test_invitation_email_is_explicit_scoped_and_uses_original_recipient(
    world, configured_mail, settings
):
    owner, reader, other, company, other_company, client = world
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/invitations/"
    other_prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{other_company.pk}/invitations/"
    invited = client.post(prefix, {"email": "invitee@example.test"}, format="json").data
    invite = invited["id"]
    token = invited["accept_path"].split(":")[1]
    endpoint = f"{prefix}{invite}/email/"
    payload = {"token": token}
    assert not mail.outbox
    client.force_login(reader)
    assert client.post(endpoint, payload, format="json").status_code == 403
    client.force_login(other)
    assert client.post(f"{other_prefix}{invite}/email/", payload, format="json").status_code == 404
    client.force_login(owner)
    assert client.post(endpoint, {"token": "a" * 43}, format="json").status_code == 404
    assert (
        client.post(endpoint, {**payload, "email": "other@example.test"}, format="json").status_code
        == 400
    )
    settings.EMAIL_HOST = ""
    assert client.post(endpoint, payload, format="json").status_code == 503
    assert APIClient().post(REQUEST, {"email": owner.email}, format="json").status_code == 503
    assert client.get("/api/v1/session/").data["email_enabled"] is False
    settings.EMAIL_HOST = "smtp.example.test"
    assert client.post(endpoint, payload, format="json").status_code == 204
    assert client.post(endpoint, payload, format="json").status_code == 429
    assert mail.outbox[0].to == ["invitee@example.test"]
    assert ORIGIN + invited["accept_path"] in mail.outbox[0].body
    assert client.delete(f"{prefix}{invite}/").status_code == 204
    assert client.post(endpoint, payload, format="json").status_code == 404
    assert len(mail.outbox) == 1
