import time
from datetime import timedelta

import pytest
from django.contrib.auth import authenticate
from django.db import connection
from django.test import override_settings
from django.utils import timezone

from foundation.models import LoginBucket

pytestmark = pytest.mark.django_db


def test_password_lockout_is_shared_by_backend_instances_and_not_reset_by_login(world):
    actor, _, _, _, _, _ = world
    for _ in range(5):
        assert authenticate(email=actor.email, password="wrong") is None
    assert LoginBucket.objects.get().failures == 5
    assert authenticate(email=actor.email, password="test-password-123!") is None
    LoginBucket.objects.update(
        locked_until=timezone.now() - timedelta(seconds=1),
        updated_at=timezone.now() - timedelta(minutes=6),
    )
    assert authenticate(email=actor.email, password="test-password-123!").pk == actor.pk
    assert LoginBucket.objects.get().failures == 0


def test_idle_sessions_expire_and_absolute_expiry_does_not_slide(world):
    actor, _, _, a, _, client = world
    assert (
        client.post(
            "/api/v1/auth/login/",
            {"email": actor.email, "password": "test-password-123!"},
            format="json",
        ).status_code
        == 200
    )
    expiry = client.session.get_expiry_date()
    session = client.session
    session["last_activity"] = time.time() - 61
    session.save()
    assert client.get("/api/v1/session/").json()["authenticated"]
    assert abs((client.session.get_expiry_date() - expiry).total_seconds()) < 1
    session = client.session
    session["last_activity"] = time.time() - 1801
    session.save()
    assert not client.get("/api/v1/session/").json()["authenticated"]


def test_admin_mfa_redirect_and_security_headers_are_not_cacheable(world):
    _, _, _, _, _, client = world
    with override_settings(ERP_REQUIRE_ADMIN_MFA=True):
        response = client.get("/admin/")
    assert response.status_code == 302
    assert response["Cache-Control"] == "no-store"
    assert "script-src 'self'" in response["Content-Security-Policy"]
    assert response["Permissions-Policy"] == "camera=(), microphone=(), geolocation=()"
    assert client.get("/api/v1/session/", HTTP_ACCEPT="text/html").status_code == 406


def test_delegated_privileged_actions_require_mfa_enrollment(world):
    from rest_framework.exceptions import PermissionDenied

    from foundation.access import change_member, require_permission, save_role
    from foundation.models import Membership

    actor, delegate, _, company, _, _ = world
    permissions = [
        "finance.configure",
        "finance.accounts",
        "finance.periods",
        "finance.post",
        "finance.reverse",
        "purchasing.approve",
        "purchasing.configure",
        "configuration.publish",
        "purchasing.order",
        "purchasing.reverse",
        "purchasing.return",
        "inventory.transfer",
        "inventory.issue",
        "inventory.reverse",
    ]
    role = save_role(actor, company.pk, "Privileged delegate", permissions)
    member = Membership.objects.get(company=company, user=delegate)
    change_member(actor, company.pk, member.pk, "member", role.pk, True)
    with override_settings(ERP_REQUIRE_ADMIN_MFA=True):
        for permission in permissions:
            with pytest.raises(PermissionDenied) as error:
                require_permission(delegate, company.pk, permission)
            assert error.value.default_code == "mfa_enrollment_required"


@pytest.mark.django_db
def test_readiness_requires_current_migrations_and_safe_role(client, settings, monkeypatch):
    from django.db.migrations.recorder import MigrationRecorder

    assert client.get("/ready/").status_code == 200
    assert client.get("/ready/")["Cache-Control"] == "no-store"
    assert client.post("/ready/").status_code == 405
    settings.ERP_ENFORCE_RUNTIME_ROLE = True
    monkeypatch.setattr("erp.health.runtime_role_is_safe", lambda: False)
    denied = client.get("/ready/")
    assert denied.status_code == 503
    assert denied.json() == {"status": "unavailable"}

    settings.ERP_ENFORCE_RUNTIME_ROLE = False
    recorder = MigrationRecorder(connection)
    recorder.migration_qs.filter(
        app="foundation", name="0006_workreference_work_scope_identity"
    ).delete()
    assert client.get("/ready/").status_code == 503
    assert client.get("/health/").status_code == 200


@pytest.mark.django_db(transaction=True)
def test_postgres_readiness_checks_the_actual_runtime_role(client, settings, runtime_role):
    settings.ERP_ENFORCE_RUNTIME_ROLE = True
    assert client.get("/ready/").status_code == 503
    with runtime_role():
        assert client.get("/ready/").status_code == 200
