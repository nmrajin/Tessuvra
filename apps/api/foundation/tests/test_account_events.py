import time
from collections import Counter
from datetime import timedelta

import pyotp
import pytest
from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from foundation.account_events import client_ip, record_account_event
from foundation.models import AccountEvent, Invitation, User
from foundation.password_reset import tokens
from foundation.security import begin_enrollment, confirm_enrollment

pytestmark = pytest.mark.django_db
AUTH = "/api/v1/auth/"
EVENTS = AUTH + "security/events/"
PASSWORD = "test-password-123!"
NEXT_PASSWORD = "salmon-bureau-window-384!"
Kind = AccountEvent.Kind


@pytest.fixture(autouse=True)
def fresh_throttles():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def configured_mail(settings):
    settings.EMAIL_HOST = "smtp.example.test"
    settings.ERP_PUBLIC_ORIGIN = "https://tessuvra.example.test"
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.DEFAULT_FROM_EMAIL = "tessuvra@example.test"


def kinds(user):
    rows = AccountEvent.objects.filter(user=user).order_by("occurred_at")
    return Counter(rows.values_list("kind", flat=True))


def login(client, user, password=PASSWORD):
    return client.post(AUTH + "login/", {"email": user.email, "password": password}, format="json")


def enroll(user):
    setup = begin_enrollment(user, PASSWORD)
    security, codes = confirm_enrollment(user, pyotp.TOTP(setup["secret"]).now())
    AccountEvent.objects.filter(user=user).delete()
    return pyotp.TOTP(setup["secret"]), codes


def test_login_without_mfa_records_one_success_and_failures_record_failures(world):
    owner = world[0]
    client = APIClient()
    assert login(client, owner, "wrong").status_code == 403
    assert kinds(owner) == {Kind.LOGIN_FAILED: 1}
    assert login(client, owner).status_code == 200
    assert kinds(owner) == {Kind.LOGIN_FAILED: 1, Kind.LOGIN_SUCCEEDED: 1}


def test_lockout_records_failures_until_locked_but_not_rejected_attempts(world):
    owner = world[0]
    client = APIClient()
    for _ in range(7):
        assert login(client, owner, "wrong").status_code == 403
    assert kinds(owner) == {Kind.LOGIN_FAILED: 5}
    assert login(client, owner).status_code == 403
    assert kinds(owner)[Kind.LOGIN_SUCCEEDED] == 0


def test_mfa_login_records_success_only_after_the_factor(world):
    owner = world[0]
    totp, _ = enroll(owner)
    client = APIClient()
    assert login(client, owner).json()["mfa_required"] is True
    assert kinds(owner) == {}
    bad = client.post(AUTH + "mfa/verify/", {"code": "000000"}, format="json")
    assert bad.status_code == 403
    assert kinds(owner) == {Kind.MFA_FAILED: 1}
    good = client.post(AUTH + "mfa/verify/", {"code": totp.at(time.time() + 30)}, format="json")
    assert good.status_code == 200
    assert kinds(owner) == {Kind.MFA_FAILED: 1, Kind.LOGIN_SUCCEEDED: 1}


def test_recovery_code_login_records_recovery_use_and_success(world):
    owner = world[0]
    _, codes = enroll(owner)
    client = APIClient()
    login(client, owner)
    response = client.post(AUTH + "mfa/verify/", {"code": codes[0]}, format="json")
    assert response.status_code == 200
    assert kinds(owner) == {Kind.RECOVERY_CODE_USED: 1, Kind.LOGIN_SUCCEEDED: 1}


def test_logout_password_change_and_mfa_enable_disable_are_recorded(world):
    owner, *_, client = world
    setup = client.post(AUTH + "security/", {"password": PASSWORD}, format="json").json()
    totp = pyotp.TOTP(setup["secret"])
    assert (
        client.post(AUTH + "security/confirm/", {"code": totp.now()}, format="json").status_code
        == 200
    )
    assert kinds(owner) == {Kind.MFA_ENABLED: 1}
    disabled = client.post(
        AUTH + "security/disable/",
        {"password": PASSWORD, "code": totp.at(time.time() + 30)},
        format="json",
    )
    assert disabled.status_code == 200
    assert kinds(owner) == {Kind.MFA_ENABLED: 1, Kind.MFA_DISABLED: 1}
    changed = client.post(
        AUTH + "security/password/",
        {"password": PASSWORD, "new_password": NEXT_PASSWORD},
        format="json",
    )
    assert changed.status_code == 204
    assert kinds(owner)[Kind.PASSWORD_CHANGED] == 1
    assert client.post(AUTH + "logout/").status_code == 204
    assert kinds(owner) == {
        Kind.MFA_ENABLED: 1,
        Kind.MFA_DISABLED: 1,
        Kind.PASSWORD_CHANGED: 1,
        Kind.LOGOUT: 1,
    }


def test_failed_password_change_and_disable_record_nothing(world):
    owner, *_, client = world
    assert (
        client.post(
            AUTH + "security/password/",
            {"password": "wrong", "new_password": NEXT_PASSWORD},
            format="json",
        ).status_code
        == 403
    )
    assert kinds(owner) == {}


def test_password_reset_completion_is_recorded(world, configured_mail):
    owner = world[0]
    response = APIClient().post(
        AUTH + "password-reset/confirm/",
        {
            "user_id": str(owner.pk),
            "token": tokens.make_token(owner),
            "new_password": NEXT_PASSWORD,
        },
        format="json",
    )
    assert response.status_code == 204
    assert kinds(owner) == {Kind.PASSWORD_RESET_COMPLETED: 1}
    again = APIClient().post(
        AUTH + "password-reset/confirm/",
        {"user_id": str(owner.pk), "token": "bad-" + "0" * 32, "new_password": NEXT_PASSWORD},
        format="json",
    )
    assert again.status_code == 400
    assert kinds(owner) == {Kind.PASSWORD_RESET_COMPLETED: 1}


def test_invitation_acceptance_is_recorded_for_the_new_account(world):
    from foundation.access import create_invitation

    actor, _, _, company, *_ = world
    _, token = create_invitation(actor, company.pk, "newcomer@example.test")
    response = APIClient().post(
        AUTH + "invitations/accept/",
        {
            "tenant_id": str(company.tenant_id),
            "token": token,
            "email": "newcomer@example.test",
            "password": "new-strong-pass-281!",
        },
        format="json",
    )
    assert response.status_code == 200
    assert Invitation.all_objects.get(email="newcomer@example.test").accepted_at
    user = User.objects.get(email="newcomer@example.test")
    assert kinds(user) == {Kind.INVITATION_ACCEPTED: 1}
    assert AccountEvent.objects.count() == 1


def test_unknown_email_creates_no_row_and_matches_wrong_password_response(world):
    owner = world[0]
    client = APIClient()
    unknown = client.post(
        AUTH + "login/", {"email": "nobody@example.test", "password": "wrong"}, format="json"
    )
    wrong = login(client, owner, "wrong")
    assert unknown.status_code == wrong.status_code == 403
    assert unknown.json() == wrong.json()
    assert AccountEvent.objects.count() == 1
    assert AccountEvent.objects.get().user_id == owner.pk


def test_users_see_only_their_own_events_newest_first_and_paginated(world):
    owner, reader, *_ = world
    now = timezone.now()
    for index in range(30):
        row = AccountEvent.objects.create(user=owner, kind=Kind.LOGIN_SUCCEEDED)
        AccountEvent.objects.filter(pk=row.pk).update(occurred_at=now - timedelta(minutes=index))
    AccountEvent.objects.create(user=reader, kind=Kind.LOGOUT, ip_address="203.0.113.5")
    client = APIClient()
    client.force_login(owner)
    first = client.get(EVENTS).json()
    assert first["count"] == 30 and len(first["results"]) == 25 and first["next"]
    assert {row["kind"] for row in first["results"]} == {Kind.LOGIN_SUCCEEDED}
    stamps = [row["occurred_at"] for row in first["results"]]
    assert stamps == sorted(stamps, reverse=True)
    second = client.get(EVENTS + "?page=2").json()
    assert len(second["results"]) == 5 and second["next"] is None
    client.force_login(reader)
    mine = client.get(EVENTS).json()
    assert mine["count"] == 1 and mine["results"][0]["kind"] == Kind.LOGOUT
    assert mine["results"][0]["ip_address"] == "203.0.113.5"
    # Another user's rows cannot be requested through filters.
    assert client.get(EVENTS + f"?user={owner.pk}").json()["count"] == 1


def test_events_require_authentication_like_other_security_endpoints(world):
    anonymous = APIClient()
    baseline = anonymous.get(AUTH + "security/")
    assert baseline.status_code in {401, 403}
    assert anonymous.get(EVENTS).status_code == baseline.status_code
    client = APIClient()
    client.force_login(world[0])
    assert client.post(EVENTS, {}, format="json").status_code == 405
    assert client.get(EVENTS).status_code == 200


def test_rows_contain_no_secrets_or_emails(world):
    owner = world[0]
    client = APIClient()
    client.post(
        AUTH + "login/",
        {"email": owner.email, "password": "wrong"},
        format="json",
        HTTP_USER_AGENT="Browser/1.0\x00\x07" + "x" * 400,
    )
    login(client, owner)
    assert {f.name for f in AccountEvent._meta.get_fields()} == {
        "id",
        "user",
        "kind",
        "occurred_at",
        "ip_address",
        "user_agent",
    }
    for row in AccountEvent.objects.values():
        text = " ".join(str(value) for value in row.values())
        for secret in ("wrong", PASSWORD, owner.email):
            assert secret not in text
    failed = AccountEvent.objects.get(kind=Kind.LOGIN_FAILED)
    assert failed.user_agent.startswith("Browser/1.0x") and len(failed.user_agent) == 300
    assert failed.ip_address == "127.0.0.1"
    assert set(client.get(EVENTS).json()["results"][0]) == {
        "kind",
        "occurred_at",
        "ip_address",
        "user_agent",
    }


@pytest.mark.parametrize(
    ("proxies", "expected"),
    [(0, "10.0.0.5"), (1, "198.51.100.7")],
)
def test_ip_derivation_honours_proxy_trust(world, settings, proxies, expected):
    owner = world[0]
    with override_settings(REST_FRAMEWORK={**settings.REST_FRAMEWORK, "NUM_PROXIES": proxies}):
        APIClient().post(
            AUTH + "login/",
            {"email": owner.email, "password": "wrong"},
            format="json",
            REMOTE_ADDR="10.0.0.5",
            HTTP_X_FORWARDED_FOR="203.0.113.9, 198.51.100.7",
        )
    assert AccountEvent.objects.get().ip_address == expected


def test_unusable_addresses_are_stored_as_null(world, settings):
    owner = world[0]
    assert client_ip(None) is None
    with override_settings(REST_FRAMEWORK={**settings.REST_FRAMEWORK, "NUM_PROXIES": 1}):
        request = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="not-an-address")
        assert client_ip(request) is None
    row = record_account_event(owner, Kind.LOGOUT)
    assert row.ip_address is None and row.user_agent == ""
    assert record_account_event(AnonymousUser(), Kind.LOGOUT) is None


def test_recording_failure_never_breaks_sign_in(world, monkeypatch):
    owner = world[0]

    def explode(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(AccountEvent.objects, "create", explode)
    assert login(APIClient(), owner).status_code == 200
    assert login(APIClient(), owner, "wrong").status_code == 403
    assert AccountEvent.objects.count() == 0


def test_prune_removes_only_rows_older_than_retention(world):
    owner = world[0]
    now = timezone.now()
    ages = {"old": 181, "edge": 179, "new": 1}
    rows = {}
    for name, days in ages.items():
        rows[name] = AccountEvent.objects.create(user=owner, kind=Kind.LOGIN_SUCCEEDED)
        AccountEvent.objects.filter(pk=rows[name].pk).update(occurred_at=now - timedelta(days=days))
    call_command("prune_account_events")
    assert set(AccountEvent.objects.values_list("pk", flat=True)) == {
        rows["edge"].pk,
        rows["new"].pk,
    }


def test_admin_is_read_only_and_platform_only(world):
    owner, reader, other, *_ = world
    model_admin = admin.site._registry[AccountEvent]
    superuser = User.objects.create_superuser("root@example.test", PASSWORD)
    for user, allowed in ((superuser, True), (owner, False), (reader, False)):
        request = RequestFactory().get("/admin/")
        request.user = user
        assert model_admin.has_view_permission(request) is allowed
        assert model_admin.has_module_permission(request) is allowed
        assert not model_admin.has_add_permission(request)
        assert not model_admin.has_change_permission(request)
        assert not model_admin.has_delete_permission(request)
    assert model_admin.list_filter == ["kind"] and model_admin.search_fields == ["user__email"]
    AccountEvent.objects.create(user=owner, kind=Kind.LOGOUT)
    client = APIClient()
    client.force_login(superuser)
    with override_settings(ERP_REQUIRE_ADMIN_MFA=False):
        page = client.get("/admin/foundation/accountevent/?q=" + owner.email.split("@")[0])
        assert page.status_code == 200 and owner.email.encode() in page.content
        assert client.get("/admin/foundation/accountevent/add/").status_code == 403


@pytest.mark.django_db(transaction=True)
def test_postgres_runtime_role_can_sign_in_and_list_events(world, runtime_role):
    from foundation.tenancy import runtime_role_is_safe

    owner = world[0]
    client = APIClient()
    with runtime_role():
        assert login(client, owner, "wrong").status_code == 403
        assert login(client, owner).status_code == 200
        listing = client.get(EVENTS).json()
        assert [row["kind"] for row in listing["results"]] == [
            Kind.LOGIN_SUCCEEDED,
            Kind.LOGIN_FAILED,
        ]
        assert runtime_role_is_safe()


def test_deleting_a_user_in_admin_is_not_blocked_by_read_only_events(world):
    superuser = User.objects.create_superuser("root@example.test", PASSWORD)
    target = User.objects.create_user("leaver@example.test", PASSWORD)
    AccountEvent.objects.create(user=target, kind=Kind.LOGOUT)
    client = APIClient()
    client.force_login(superuser)
    url = f"/admin/foundation/user/{target.pk}/delete/"
    with override_settings(ERP_REQUIRE_ADMIN_MFA=False):
        page = client.get(url)
        assert page.status_code == 200 and not page.context_data["perms_lacking"]
        assert client.post(url, {"post": "yes"}).status_code == 302
    assert not User.objects.filter(pk=target.pk).exists()
    assert not AccountEvent.objects.filter(user_id=target.pk).exists()


def test_mfa_failures_stop_being_recorded_once_the_factor_is_locked(world):
    owner = world[0]
    totp, _ = enroll(owner)
    client = APIClient()
    login(client, owner)
    url = AUTH + "mfa/verify/"
    for _ in range(8):
        assert client.post(url, {"code": "000000"}, format="json").status_code == 403
    assert kinds(owner) == {Kind.MFA_FAILED: 5}
    good = client.post(url, {"code": totp.at(time.time() + 30)}, format="json")
    assert good.status_code == 403
    assert kinds(owner) == {Kind.MFA_FAILED: 5}
