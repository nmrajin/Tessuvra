import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import date
from decimal import Decimal
from threading import Barrier, Event

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from accounting.models import (
    Account,
    AccountingPeriod,
    JournalCounter,
    JournalEntry,
    JournalLine,
    LedgerSetup,
)
from accounting.services import (
    LedgerConflict,
    cancel_journal,
    post_journal,
    report_scope,
    reverse_journal,
    save_account,
    save_journal,
    save_period,
    save_setup,
    set_period_state,
)
from foundation.models import CompanyRole, Membership, Tenant, TenantMembership, User
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import _database_scope, tenant_scope

pytestmark = pytest.mark.django_db
DAY = date(2026, 1, 15)


def setup(world, precision=2, independent=True):
    owner, preparer, other, company, _, client = world
    revision = current_revision(company)
    payload = dict(revision.payload)
    payload["modules"] = ["finance"]
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    role = CompanyRole.objects.create(
        company=company,
        name="Finance preparer",
        permissions=["finance.read", "finance.draft", "finance.post"],
    )
    Membership.objects.filter(company=company, user=preparer).update(custom_role=role)
    ledger = save_setup(owner, company.pk, 0, precision, independent)
    period = save_period(
        owner,
        company.pk,
        {"code": "2026", "name": "2026", "starts_on": "2026-01-01", "ends_on": "2026-12-31"},
    )
    accounts = [
        save_account(
            owner, company.pk, {"code": code, "name": name, "kind": kind, "is_active": True}
        )
        for code, name, kind in [("1000", "Bank", "asset"), ("3000", "Capital", "equity")]
    ]
    return owner, preparer, company, ledger, period, accounts, client


def values(accounts, amount="100", credit=None):
    return {
        "entry_date": DAY,
        "description": "Capital contribution",
        "reference": "REF-1",
        "lines": [
            {
                "account_id": str(accounts[0].pk),
                "debit": amount,
                "credit": "0",
                "memo": "Bank receipt",
            },
            {
                "account_id": str(accounts[1].pk),
                "debit": "0",
                "credit": credit or amount,
                "memo": "Owner contribution",
            },
        ],
    }


def draft(state, amount="100", credit=None):
    owner, preparer, company, ledger, period, accounts, client = state
    return save_journal(
        preparer, company.pk, values(accounts, amount, credit), client_token=uuid.uuid4()
    )[0]


@pytest.mark.parametrize("mode", ["saas", "standalone"])
def test_journal_post_reversal_and_trial_balance_api(world, settings, mode):
    state = setup(world)
    owner, preparer, company, ledger, period, accounts, client = state
    settings.ERP_DEPLOYMENT_MODE = mode
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    client.force_login(preparer)
    body = {**values(accounts), "client_token": str(uuid.uuid4())}
    created = client.post(prefix + "journals/", body, format="json")
    assert created.status_code == 201, created.data
    row = created.json()
    assert row["is_balanced"] and not row["can_post"]
    assert client.post(prefix + "journals/", body, format="json").status_code == 200
    assert (
        client.post(
            prefix + f"journals/{row['id']}/post/", {"version": 1}, format="json"
        ).status_code
        == 403
    )
    client.force_login(owner)
    posted = client.post(prefix + f"journals/{row['id']}/post/", {"version": 1}, format="json")
    assert posted.status_code == 200, posted.data
    assert posted.json()["number"] == "JV-2026-000001"
    assert (
        client.post(
            prefix + f"journals/{row['id']}/post/", {"version": 1}, format="json"
        ).status_code
        == 200
    )
    report = client.get(prefix + "trial-balance/?as_of=2026-01-15").json()
    assert report["total_debits"] == report["total_credits"] == "100.0000"
    assert report["total_balance_debits"] == report["total_balance_credits"] == "100.0000"
    assert (
        client.put(
            prefix + f"journals/{row['id']}/", {**values(accounts), "version": 2}, format="json"
        ).status_code
        == 409
    )
    reversal = {
        "version": 2,
        "entry_date": "2026-01-16",
        "note": "Contribution was entered in error",
    }
    result = client.post(prefix + f"journals/{row['id']}/reverse/", reversal, format="json")
    assert result.status_code == 201, result.data
    assert result.json()["reverses_id"] == row["id"]
    assert (
        client.post(prefix + f"journals/{row['id']}/reverse/", reversal, format="json").status_code
        == 200
    )
    report = client.get(prefix + "trial-balance/?as_of=2026-01-16").json()
    assert report["total_debits"] == report["total_credits"] == "200.0000"
    assert report["total_balance_debits"] == report["total_balance_credits"] == "0.0000"
    assert (
        client.get(prefix + f"journals/{row['id']}/").json()["reversal_id"] == result.json()["id"]
    )
    assert client.delete(prefix + f"journals/{row['id']}/").status_code == 405
    assert "lines" not in client.get(prefix + "journals/").json()["results"][0]


def test_unbalanced_draft_never_posts_or_consumes_number(world):
    state = setup(world)
    owner, _, company, _, _, _, _ = state
    row = draft(state, credit="99")
    with pytest.raises(ValidationError, match="equal"):
        post_journal(owner, company.pk, row.pk, 1)
    assert not JournalCounter.objects.exists()
    row.refresh_from_db()
    assert row.status == "draft" and row.version == 1


@pytest.mark.parametrize("amount", ["NaN", "Infinity", "-1", "0", "0.001", "100000000000000000000"])
def test_invalid_amounts_have_no_journal_effect(world, amount):
    state = setup(world)
    with pytest.raises(ValidationError):
        draft(state, amount)
    assert not JournalEntry.objects.exists() and not JournalLine.objects.exists()


def test_draft_retry_stale_versions_and_all_preparers_are_retained(world):
    state = setup(world)
    owner, preparer, company, ledger, period, accounts, _ = state
    token = uuid.uuid4()
    row, _ = save_journal(preparer, company.pk, values(accounts), client_token=token)
    with pytest.raises(LedgerConflict):
        save_journal(
            preparer, company.pk, {**values(accounts), "reference": "Changed"}, client_token=token
        )
    row, _ = save_journal(
        owner, company.pk, {**values(accounts), "description": "Reviewed and edited"}, row.pk, 1
    )
    assert set(row.preparer_ids) == {str(owner.pk), str(preparer.pk)}
    with pytest.raises(LedgerConflict):
        save_journal(preparer, company.pk, values(accounts), row.pk, 1)
    for actor in [owner, preparer]:
        with pytest.raises(PermissionDenied):
            post_journal(actor, company.pk, row.pk, 2)
    Membership.objects.create(company=company, user=world[2], role="admin")
    assert post_journal(world[2], company.pk, row.pk, 2)[0].status == "posted"


def test_posting_policy_is_snapshotted_and_currency_precision_fixed(world):
    state = setup(world)
    owner, preparer, company, ledger, period, accounts, _ = state
    old = draft(state)
    save_setup(owner, company.pk, 1, 2, False)
    with pytest.raises(PermissionDenied):
        post_journal(preparer, company.pk, old.pk, 1)
    new, _ = save_journal(owner, company.pk, values(accounts), client_token=uuid.uuid4())
    assert post_journal(owner, company.pk, new.pk, 1)[0].status == "posted"
    with pytest.raises(ValidationError):
        save_setup(owner, company.pk, 2, 4, False)


def test_period_close_reopen_dates_and_archive_history(world):
    state = setup(world)
    owner, preparer, company, ledger, period, accounts, client = state
    row = draft(state)
    with pytest.raises(LedgerConflict):
        set_period_state(owner, company.pk, period.pk, 1, True, "Close with pending draft")
    post_journal(owner, company.pk, row.pk, 1)
    set_period_state(owner, company.pk, period.pk, 1, True, "Period reconciled")
    with pytest.raises(LedgerConflict):
        reverse_journal(owner, company.pk, row.pk, 2, DAY, "Closed period correction")
    next_period = save_period(
        owner,
        company.pk,
        {"code": "2027", "name": "Next year", "starts_on": "2027-01-01", "ends_on": "2027-12-31"},
    )
    for account in accounts:
        save_account(
            owner,
            company.pk,
            {"code": account.code, "name": account.name, "kind": account.kind, "is_active": False},
            account.pk,
            1,
        )
    correction, _ = reverse_journal(
        owner, company.pk, row.pk, 2, date(2027, 1, 1), "Correct in the next open period"
    )
    assert correction.period_id == next_period.pk
    with pytest.raises(LedgerConflict):
        reverse_journal(owner, company.pk, correction.pk, 2, date(2027, 1, 1), "Reverse a reversal")
    set_period_state(owner, company.pk, period.pk, 2, False, "Reopen after review")
    with pytest.raises(ValidationError):
        save_period(
            owner,
            company.pk,
            {
                "code": period.code,
                "name": period.name,
                "starts_on": "2026-01-02",
                "ends_on": "2026-12-31",
            },
            period.pk,
            3,
        )
    with pytest.raises(ValidationError):
        save_period(
            owner,
            company.pk,
            {
                "code": "OVERLAP",
                "name": "Overlap",
                "starts_on": "2026-12-31",
                "ends_on": "2027-01-02",
            },
        )


def test_cancelled_drafts_and_disabled_module_history(world):
    state = setup(world)
    owner, preparer, company, ledger, period, accounts, client = state
    row = draft(state)
    cancelled = cancel_journal(preparer, company.pk, row.pk, 1, "Duplicate draft")
    with pytest.raises(LedgerConflict):
        post_journal(owner, company.pk, cancelled.pk, 2)
    source = draft(state)
    post_journal(owner, company.pk, source.pk, 1)
    revision = current_revision(company)
    payload = dict(revision.payload)
    payload["modules"] = []
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    with pytest.raises(PermissionDenied):
        draft(state)
    assert (
        reverse_journal(owner, company.pk, source.pk, 2, DAY, "Correct historical posting")[
            0
        ].status
        == "posted"
    )
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    assert client.get(prefix + "journals/").json()["count"] == 3


def test_trial_totals_cover_all_pages_and_archived_accounts(world):
    state = setup(world)
    owner, preparer, company, ledger, period, accounts, client = state
    row = draft(state)
    post_journal(owner, company.pk, row.pk, 1)
    for i in range(30):
        save_account(
            owner,
            company.pk,
            {"code": f"Z{i:03}", "name": f"Unused {i}", "kind": "expense", "is_active": True},
        )
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    report = client.get(prefix + "trial-balance/?as_of=2026-01-15&page=2").json()
    assert report["count"] == 32 and len(report["results"]) == 7
    assert report["total_balance_debits"] == report["total_balance_credits"] == "100.0000"
    before = client.get(prefix + "trial-balance/?as_of=2026-01-01").json()
    assert before["total_debits"] == "0.0000"
    assert client.get(prefix + "trial-balance/?as_of=2026-01-15&search=Bank").status_code == 400
    assert client.get(prefix + "trial-balance/?as_of=invalid").status_code == 400
    assert (
        client.post(
            prefix + "journals/",
            {**values(accounts), "client_token": str(uuid.uuid4()), "company_id": str(company.pk)},
            format="json",
        ).status_code
        == 400
    )
    client.force_login(world[2])
    assert client.get(prefix + "journals/").status_code == 404


def test_native_admin_shared_account_save_and_journal_readonly(world):
    state = setup(world)
    owner, _, company, _, _, accounts, client = state
    account = accounts[0]
    url = f"/admin/accounting/account/{account.pk}/change/?tenant={company.tenant_id}"
    body = {"name": "Cash at bank", "is_active": "on", "expected_version": 1, "_save": "Save"}
    assert client.post(url, body).status_code == 302
    assert client.post(url, {**body, "name": "Stale label"}).status_code == 302
    account.refresh_from_db()
    assert account.name == "Cash at bank" and account.version == 2
    row = draft(state)
    post_journal(owner, company.pk, row.pk, 1)
    response = client.get(
        f"/admin/accounting/journalentry/{row.pk}/change/?tenant={company.tenant_id}"
    )
    assert response.status_code == 200 and b'name="_save"' not in response.content


@pytest.mark.django_db(transaction=True)
def test_postgres_guards_block_unbalanced_posted_edits_and_forged_reversals(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL financial triggers required.")
    state = setup(world)
    owner, preparer, company, ledger, period, accounts, _ = state
    bad = draft(state, credit="99")
    with pytest.raises(IntegrityError), transaction.atomic():
        JournalEntry.objects.filter(pk=bad.pk).update(
            status="posted", number="FORGED", posted_by=owner, posted_at=timezone.now()
        )
    tiny = draft(state)
    with pytest.raises(IntegrityError), transaction.atomic():
        tiny.lines.filter(position=1).update(debit=Decimal("0.001"))
        tiny.lines.filter(position=2).update(credit=Decimal("0.001"))
        JournalEntry.objects.filter(pk=tiny.pk).update(
            status="posted", number="TINY", posted_by=owner, posted_at=timezone.now()
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        AccountingPeriod.objects.create(
            company=company,
            code="RAW-OVERLAP",
            name="Invalid",
            starts_on=date(2026, 6, 1),
            ends_on=date(2026, 7, 1),
            updated_by=owner,
        )
    source = draft(state)
    post_journal(owner, company.pk, source.pk, 1)
    for change in [
        lambda: JournalEntry.objects.filter(pk=source.pk).update(description="Tampered"),
        lambda: JournalEntry.objects.filter(pk=source.pk).delete(),
        lambda: source.lines.all().update(debit=0),
        lambda: source.lines.all().delete(),
        lambda: LedgerSetup.objects.filter(pk=ledger.pk).update(decimal_places=4),
        lambda: Account.objects.filter(pk=accounts[0].pk).update(code="REUSED"),
    ]:
        with pytest.raises(IntegrityError), transaction.atomic():
            change()
    with pytest.raises(IntegrityError), transaction.atomic():
        forged = JournalEntry.objects.create(
            company=company,
            ledger=ledger,
            period=period,
            entry_date=DAY,
            description="Forged reversal",
            client_token=uuid.uuid4(),
            creation_hash="x" * 64,
            created_by=owner,
            updated_by=owner,
            preparer_ids=[str(owner.pk)],
            independent_posting=False,
            reverses=source,
        )
        for position, account in enumerate(accounts, 1):
            JournalLine.objects.create(
                company=company,
                journal=forged,
                position=position,
                account=account,
                debit=10 if position == 1 else 0,
                credit=10 if position == 2 else 0,
            )
        JournalEntry.objects.filter(pk=forged.pk).update(
            status="posted", number="FORGED", posted_by=owner, posted_at=timezone.now()
        )
    assert not JournalEntry.objects.filter(reverses=source).exists()


@pytest.mark.django_db(transaction=True)
def test_postgres_finance_rls_and_composite_references(world, runtime_role):
    state = setup(world)
    owner, _, company, ledger, period, accounts, _ = state
    source = draft(state)
    post_journal(owner, company.pk, source.pk, 1)
    editable = draft(state)
    foreign_account = save_account(
        world[2],
        world[4].pk,
        {"code": "OTHER", "name": "Other company", "kind": "asset", "is_active": True},
    )
    foreign = Tenant.objects.create(name="Foreign ledger tenant", slug="foreign-ledger")
    TenantMembership.objects.create(tenant=foreign, user=owner)
    models = [LedgerSetup, Account, AccountingPeriod, JournalCounter, JournalEntry, JournalLine]
    with runtime_role():
        with tenant_scope(owner, company.tenant_id):
            assert all(model.all_objects.exists() for model in models)
            with pytest.raises(IntegrityError), transaction.atomic():
                JournalLine.objects.filter(journal=editable).update(account=foreign_account)

            with pytest.raises(IntegrityError), transaction.atomic():
                JournalLine.objects.filter(journal=source).update(company=world[4])
            with pytest.raises(IntegrityError), transaction.atomic():
                AccountingPeriod.objects.filter(pk=period.pk).update(starts_on=date(2026, 2, 1))
        with _database_scope(None):
            assert not any(model.all_objects.exists() for model in models)
        with tenant_scope(owner, foreign.pk):
            assert not any(model.all_objects.exists() for model in models)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("different_actor", [False, True])
def test_parallel_posting_has_one_number_and_one_effect(world, different_actor):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks required.")
    state = setup(world)
    owner, preparer, company, ledger, period, accounts, _ = state
    row = draft(state)
    Membership.objects.create(company=company, user=world[2], role="admin")
    barrier = Barrier(2)

    def run(index):
        connections.close_all()
        try:
            user = User.objects.get(pk=world[2].pk if different_actor and index else owner.pk)
            barrier.wait(timeout=10)
            with tenant_scope(user, company.tenant_id):
                try:
                    _, created = post_journal(user, company.pk, row.pk, 1)
                    return "posted" if created else "retry"
                except LedgerConflict:
                    return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, [0, 1])) == (
            ["conflict", "posted"] if different_actor else ["posted", "retry"]
        )
    assert (
        JournalCounter.objects.get().value == 1
        and JournalEntry.objects.filter(status="posted").count() == 1
    )


@pytest.mark.django_db(transaction=True)
def test_parallel_reversal_is_retry_safe(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks required.")
    state = setup(world)
    owner, _, company, _, _, _, _ = state
    row = draft(state)
    post_journal(owner, company.pk, row.pk, 1)
    barrier = Barrier(2)

    def run(_):
        connections.close_all()
        try:
            user = User.objects.get(pk=owner.pk)
            barrier.wait(timeout=10)
            with tenant_scope(user, company.tenant_id):
                return reverse_journal(user, company.pk, row.pk, 2, DAY, "Concurrent correction")[1]
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, [0, 1])) == [False, True]
    assert (
        JournalCounter.objects.get().value == 2
        and JournalEntry.objects.filter(reverses=row).count() == 1
    )


@pytest.mark.django_db(transaction=True)
def test_postgres_high_precision_money_is_exact(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL NUMERIC precision required.")
    state = setup(world, precision=4)
    owner, _, company, _, _, _, client = state
    amount = "99999999999999999999.9999"
    row = draft(state, amount)
    post_journal(owner, company.pk, row.pk, 1)
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    report = client.get(prefix + "trial-balance/?as_of=2026-01-15").json()
    assert (
        Decimal(report["total_debits"])
        == Decimal(amount)
        == Decimal(report["total_balance_debits"])
    )


@pytest.mark.django_db(transaction=True)
def test_report_read_keeps_posting_out_of_its_snapshot(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL shared row locks required.")
    state = setup(world)
    owner, _, company, _, _, _, client = state
    row = draft(state)
    started = Event()

    def writer():
        connections.close_all()
        try:
            actor = User.objects.get(pk=owner.pk)
            started.set()
            with tenant_scope(actor, company.tenant_id):
                return post_journal(actor, company.pk, row.pk, 1)[1]
        finally:
            connections.close_all()

    prefix = (
        f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
        "trial-balance/?as_of=2026-01-15"
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        with tenant_scope(owner, company.tenant_id), report_scope(owner, company.pk):
            future = pool.submit(writer)
            assert started.wait(timeout=10)
            with pytest.raises(FutureTimeout):
                future.result(timeout=0.2)
            report = client.get(prefix).json()
            assert report["total_debits"] == "0.0000"
            assert all(item["debit_total"] == "0.0000" for item in report["results"])
        assert future.result(timeout=10)
    assert client.get(prefix).json()["total_debits"] == "100.0000"
