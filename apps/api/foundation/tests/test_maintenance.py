import io
from datetime import timedelta

import pytest
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from foundation.management.commands import run_maintenance
from foundation.models import AccountEvent, LoginBucket, User

pytestmark = pytest.mark.django_db


@pytest.fixture
def stale_and_fresh():
    now = timezone.now()
    user = User.objects.create_user("maint@example.test", "test-password-123!")
    old_bucket = LoginBucket.objects.create(key="a" * 64)
    new_bucket = LoginBucket.objects.create(key="b" * 64)
    LoginBucket.objects.filter(pk=old_bucket.pk).update(updated_at=now - timedelta(days=8))
    old_event = AccountEvent.objects.create(user=user, kind=AccountEvent.Kind.LOGOUT)
    new_event = AccountEvent.objects.create(user=user, kind=AccountEvent.Kind.LOGOUT)
    AccountEvent.objects.filter(pk=old_event.pk).update(occurred_at=now - timedelta(days=181))
    expired = Session.objects.create(
        session_key="expired", session_data="x", expire_date=now - timedelta(days=1)
    )
    live = Session.objects.create(
        session_key="live", session_data="x", expire_date=now + timedelta(days=1)
    )
    return {
        "old_bucket": old_bucket,
        "new_bucket": new_bucket,
        "old_event": old_event,
        "new_event": new_event,
        "expired": expired,
        "live": live,
    }


@pytest.fixture
def no_connection_close(monkeypatch):
    monkeypatch.setattr(run_maintenance, "close_old_connections", lambda: None)


def test_one_shot_runs_every_task(stale_and_fresh):
    out = io.StringIO()
    call_command("run_maintenance", stdout=out)
    assert list(LoginBucket.objects.values_list("pk", flat=True)) == [
        stale_and_fresh["new_bucket"].pk
    ]
    assert list(AccountEvent.objects.values_list("pk", flat=True)) == [
        stale_and_fresh["new_event"].pk
    ]
    assert list(Session.objects.values_list("pk", flat=True)) == ["live"]
    assert out.getvalue().splitlines() == [
        "prune_login_buckets: ok",
        "prune_account_events: ok",
        "clearsessions: ok",
    ]


def test_a_failing_task_does_not_stop_the_rest(stale_and_fresh, monkeypatch):
    real = run_maintenance.call_command

    def flaky(name, *args, **kwargs):
        if name == "prune_account_events":
            raise RuntimeError("secret-detail-42")
        return real(name, *args, **kwargs)

    monkeypatch.setattr(run_maintenance, "call_command", flaky)
    out = io.StringIO()
    with pytest.raises(CommandError) as raised:
        call_command("run_maintenance", stdout=out)
    assert "prune_account_events" in str(raised.value)
    assert "secret-detail-42" not in str(raised.value)
    text = out.getvalue()
    assert "prune_login_buckets: ok" in text
    assert "prune_account_events: failed" in text
    assert "clearsessions: ok" in text
    assert "secret-detail-42" not in text
    assert LoginBucket.objects.count() == 1
    assert AccountEvent.objects.count() == 2
    assert Session.objects.count() == 1


def test_unsafe_runtime_role_runs_nothing(stale_and_fresh, monkeypatch):
    calls = []
    monkeypatch.setattr(run_maintenance, "call_command", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(run_maintenance, "runtime_role_is_safe", lambda: False)
    with override_settings(ERP_ENFORCE_RUNTIME_ROLE=True):
        with pytest.raises(CommandError, match="runtime database role"):
            call_command("run_maintenance")
    assert calls == []
    assert LoginBucket.objects.count() == 2


class StopLoop(Exception):
    pass


def test_watch_repeats_and_survives_a_failing_run(no_connection_close, monkeypatch):
    runs = []
    sleeps = []

    def fake_call(name, *args, **kwargs):
        runs.append(name)
        if name == "prune_login_buckets" and len(runs) <= 3:
            raise RuntimeError("boom")

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise StopLoop

    monkeypatch.setattr(run_maintenance, "call_command", fake_call)
    monkeypatch.setattr(run_maintenance.time, "sleep", fake_sleep)
    with pytest.raises(StopLoop):
        call_command("run_maintenance", "--watch", "--interval", "600", stdout=io.StringIO())
    assert runs == list(run_maintenance.TASKS) * 3
    assert sleeps == [600, 600, 600]


def test_watch_defaults_to_daily(no_connection_close, monkeypatch):
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        raise StopLoop

    monkeypatch.setattr(run_maintenance, "call_command", lambda *a, **k: None)
    monkeypatch.setattr(run_maintenance.time, "sleep", fake_sleep)
    with pytest.raises(StopLoop):
        call_command("run_maintenance", "--watch", stdout=io.StringIO())
    assert sleeps == [86400]


@pytest.mark.parametrize("interval", ["299", "0", "-5"])
def test_interval_below_the_minimum_is_rejected(interval, monkeypatch):
    calls = []
    monkeypatch.setattr(run_maintenance, "call_command", lambda *a, **k: calls.append(a))
    with pytest.raises(CommandError, match="at least 300"):
        call_command("run_maintenance", "--watch", "--interval", interval)
    assert calls == []
