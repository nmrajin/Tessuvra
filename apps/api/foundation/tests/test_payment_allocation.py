import importlib
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from rest_framework.exceptions import PermissionDenied

from accounting.banking import import_statement, match_group
from accounting.models import JournalLine, PayableEntry
from accounting.payables import pay_many, payment_entry, post, reverse, write_entry
from accounting.payables_opening import import_opening
from accounting.services import LedgerConflict, save_account, set_period_state
from accounting.valuation import company_day
from foundation.tenancy import runtime_role_is_safe, tenant_scope
from masters.models import Partner
from masters.services import save_master

from .test_partner_statements import statement
from .test_payables import command, ledger_net, supplier_setup
from .test_supplier_matching import prefix_for
from .test_supplier_opening import opening_values
from .test_unmatched_bills import expense_account, unmatched
from .test_valuation import receive, return_stock

pytestmark = pytest.mark.django_db


def three_bills(world):
    """An opening bill, a receipt-matched bill and an unmatched bill of one supplier."""
    state, setup = supplier_setup(world)
    owner, company, *_ = state
    import_opening(owner, company.pk, **opening_values(state))
    opening = PayableEntry.objects.get(kind="bill", opening__isnull=False)
    matched, _ = command(state, "bill", receive(state, "2"), "24.69", "SUP-1")
    unmatched_bill, _ = unmatched(state, expense_account(state), "UNM-1", "40")
    return state, setup, [opening, matched, unmatched_bill]


def allocation(bills, amounts=("10", "5.5", "3")):
    return [
        {"bill_id": str(bill.pk), "amount": amount}
        for bill, amount in zip(bills, amounts, strict=False)
    ]


def values(state, bills, **changes):
    return {
        "client_token": uuid.uuid4(),
        "supplier_id": state[4].supplier_id,
        "reference": "pay-1",
        "allocations": allocation(bills),
        **changes,
    }


def payments(company):
    return PayableEntry.objects.filter(company=company, kind="payment")


def outstanding(client, company, bill):
    return client.get(prefix_for(company) + f"{bill.pk}/").json()["outstanding"]


def test_one_payment_is_split_across_three_bills(world):
    state, setup, bills = three_bills(world)
    owner, company, _, _, order, client, *_ = state
    root = prefix_for(company)
    body = {
        "client_token": str(uuid.uuid4()),
        "supplier_id": str(order.supplier_id),
        "reference": "pay-1",
        "note": "Wire transfer",
        "allocations": allocation(bills),
    }
    response = client.post(root + "payments/allocated/", body, format="json")
    assert response.status_code == 201, response.data
    data = response.json()
    assert data["total"] == "18.5000" and len(data["results"]) == 3
    assert [row["amount"] for row in data["results"]] == ["10.0000", "5.5000", "3.0000"]
    assert [row["bill_id"] for row in data["results"]] == [str(bill.pk) for bill in bills]
    assert {row["reference"] for row in data["results"]} == {"PAY-1"}
    assert {row["allocation_token"] for row in data["results"]} == {body["client_token"]}
    assert payments(company).count() == 3
    assert [outstanding(client, company, bill) for bill in bills] == [
        "15.5000",
        "19.1900",
        "37.0000",
    ]
    for row in data["results"]:
        entry = PayableEntry.objects.get(pk=row["id"])
        assert entry.journal.status == "posted" and entry.bank_account_id == setup.bank_account_id
        lines = {line.account_id: line.debit - line.credit for line in entry.journal.lines.all()}
        assert lines == {
            setup.payable_account_id: Decimal(row["amount"]),
            setup.bank_account_id: -Decimal(row["amount"]),
        }
    assert ledger_net(setup.payable_account) == Decimal("71.69")
    assert ledger_net(setup.bank_account) == Decimal("18.5")
    summary = client.get(root + "summary/").json()
    assert summary["total"] == summary["ledger_total"] == "71.6900"
    assert summary["difference"] == "0.0000"
    today = company_day(company)
    aging = client.get(root + "aging/", {"as_of": today}).json()
    assert aging["totals"]["net"] == aging["ledger_total"] == "71.6900"
    assert aging["difference"] == "0.0000"
    report = statement(
        client, root, "supplier_id", str(order.supplier_id), today - timedelta(days=3), today
    )
    paid = [line for line in report["lines"] if line["kind"] == "Supplier payment"]
    assert sorted(line["decrease"] for line in paid) == ["10.0000", "3.0000", "5.5000"]
    assert report["closing_balance"] == "71.6900"


def test_invalid_allocations_create_nothing(world):
    state, _, bills = three_bills(world)
    owner, company, _, _, order, client, *_ = state
    other = save_master(
        Partner, owner, company.pk, {"code": "OTHER", "name": "Other seller", "is_supplier": True}
    )
    foreign, _ = unmatched(
        state, expense_account(state, "EXP-2"), "OTH-1", "5", supplier_id=other.pk
    )
    before = PayableEntry.objects.count()

    def attempt(error, **changes):
        with pytest.raises(error):
            pay_many(owner, company.pk, **values(state, bills, **changes))
        assert PayableEntry.objects.count() == before

    attempt(ValidationError, allocations=allocation([bills[0], foreign], ("1", "1")))
    attempt(ValidationError, allocations=allocation([bills[0], bills[0]], ("1", "2")))
    attempt(ValidationError, allocations=allocation(bills[:1], ("1",)))
    attempt(ValidationError, allocations=allocation(bills * 17, ("1",) * 51))
    attempt(LedgerConflict, allocations=allocation(bills[:2], ("1", "24.70")))
    attempt(ValidationError, allocations=allocation(bills[:2], ("1", "0")))
    attempt(ValidationError, allocations=allocation(bills[:2], ("1", "1.001")))
    attempt(ValidationError, allocations=allocation(bills[:2], ("1", "-1")))
    attempt(ValidationError, supplier_id=None)
    attempt(ValidationError, bank_account_id=uuid.uuid4())
    assert not payments(company).exists()

    root = prefix_for(company) + "payments/allocated/"
    body = {
        "client_token": str(uuid.uuid4()),
        "supplier_id": str(order.supplier_id),
        "reference": "api",
        "allocations": allocation(bills[:2], ("1", "2")),
    }
    single = {**body, "allocations": body["allocations"][:1]}
    assert client.post(root, single, format="json").status_code == 400
    assert client.post(root, {**body, "extra": 1}, format="json").status_code == 400
    over = {**body, "allocations": allocation(bills[:2], ("1", "99"))}
    assert client.post(root, over, format="json").status_code == 409
    client.force_login(world[1])
    assert client.post(root, body, format="json").status_code == 403
    with pytest.raises(PermissionDenied):
        pay_many(world[1], company.pk, **values(state, bills))
    assert PayableEntry.objects.count() == before


def test_pending_return_credit_blocks_the_whole_payment(world):
    state, _ = supplier_setup(world)
    owner, company, *_ = state
    receipt = receive(state, "2")
    bill, _ = command(state, "bill", receipt, "24.69", "SUP-1")
    other, _ = unmatched(state, expense_account(state), "UNM-1", "40")
    returned = return_stock(state, receipt)
    bills = [bill, other]
    with pytest.raises(LedgerConflict, match="before paying"):
        pay_many(
            owner, company.pk, **values(state, bills, allocations=allocation(bills, ("1", "2")))
        )
    assert not payments(company).exists()
    command(state, "credit", returned, "13.00", "CREDIT-1")
    rows, created = pay_many(
        owner, company.pk, **values(state, bills, allocations=allocation(bills, ("1", "2")))
    )
    assert created and len(rows) == 2


def test_closed_period_rejects_the_whole_payment(world):
    state, _, bills = three_bills(world)
    owner, company, *_, period = state
    before = PayableEntry.objects.count()
    set_period_state(owner, company.pk, period.pk, 1, True, "Close for test")
    with pytest.raises((LedgerConflict, ValidationError)):
        pay_many(owner, company.pk, **values(state, bills))
    assert PayableEntry.objects.count() == before


def test_replay_returns_stored_entries_and_conflicts_are_rejected(world):
    state, _, bills = three_bills(world)
    owner, company, _, _, order, client, *_ = state
    request = values(state, bills)
    rows, created = pay_many(owner, company.pk, **request)
    assert created and len(rows) == 3
    reversal, _ = reverse(owner, company.pk, rows[0].pk, uuid.uuid4(), "Fix")
    assert reversal.allocation_token is None
    replay, created = pay_many(owner, company.pk, **request)
    assert not created and [row.pk for row in replay] == [row.pk for row in rows]
    shuffled = {**request, "allocations": list(reversed(request["allocations"]))}
    again, created = pay_many(owner, company.pk, **shuffled)
    assert not created and {row.pk for row in again} == {row.pk for row in rows}
    changed = {**request, "allocations": allocation(bills, ("10", "5.5", "3.01"))}
    with pytest.raises(LedgerConflict):
        pay_many(owner, company.pk, **changed)
    with pytest.raises(LedgerConflict):
        pay_many(owner, company.pk, **{**request, "reference": "OTHER"})
    with pytest.raises(LedgerConflict):
        pay_many(owner, company.pk, **{**request, "note": "Changed"})
    assert payments(company).count() == 4

    single, _ = post(owner, company.pk, "payment", bills[0].pk, uuid.uuid4(), "PLAIN", "1")
    with pytest.raises(LedgerConflict):
        pay_many(
            owner,
            company.pk,
            **values(state, bills, client_token=single.client_token, reference="NEW"),
        )
    with pytest.raises(LedgerConflict):
        post(owner, company.pk, "payment", bills[1].pk, request["client_token"], "OTHER-2", "1")
    with pytest.raises(LedgerConflict):
        pay_many(owner, company.pk, **values(state, bills[:2], reference="PLAIN"))
    root = prefix_for(company) + "payments/allocated/"
    api = {
        "client_token": str(request["client_token"]),
        "supplier_id": str(order.supplier_id),
        "reference": "pay-1",
        "allocations": request["allocations"],
    }
    assert client.post(root, api, format="json").status_code == 200


def test_one_allocated_payment_reverses_on_its_own(world):
    state, _, bills = three_bills(world)
    owner, company, _, _, _, client, *_ = state
    rows, _ = pay_many(owner, company.pk, **values(state, bills))
    endpoint = prefix_for(company) + f"{rows[1].pk}/reverse/"
    body = {"client_token": str(uuid.uuid4()), "note": "Wrong"}
    response = client.post(endpoint, body, format="json")
    assert response.status_code == 201, response.data
    assert [outstanding(client, company, bill) for bill in bills] == [
        "15.5000",
        "24.6900",
        "37.0000",
    ]
    assert PayableEntry.objects.filter(allocation_token=rows[0].allocation_token).count() == 3


def cash_account(owner, company, code, **fields):
    return save_account(
        owner,
        company.pk,
        {"code": code, "name": code, "kind": "asset", "is_active": True, **fields},
    )


def test_alternate_bank_account_applies_to_every_entry_and_matches_one_withdrawal(world):
    state, setup, bills = three_bills(world)
    owner, company, _, _, order, client, *_ = state
    alternate = cash_account(owner, company, "ALT-CASH")
    request = values(state, bills, bank_account_id=alternate.pk)
    rows, created = pay_many(owner, company.pk, **request)
    assert created and {row.bank_account_id for row in rows} == {alternate.pk}
    assert ledger_net(alternate) == Decimal("18.5") and ledger_net(setup.bank_account) == 0
    again, created = pay_many(owner, company.pk, **request)
    assert not created and len(again) == 3
    with pytest.raises(LedgerConflict):
        pay_many(owner, company.pk, **{**request, "bank_account_id": setup.bank_account_id})
    with pytest.raises(LedgerConflict):
        pay_many(owner, company.pk, **{**request, "bank_account_id": None})
    liability = save_account(
        owner,
        company.pk,
        {"code": "LIAB", "name": "Loan", "kind": "liability", "is_active": True},
    )
    with pytest.raises(ValidationError):
        pay_many(
            owner,
            company.pk,
            **values(state, bills, reference="bad-1", bank_account_id=liability.pk),
        )
    with pytest.raises(ValidationError):
        pay_many(
            owner,
            company.pk,
            **values(state, bills, reference="bad-2", bank_account_id=setup.payable_account_id),
        )

    today = company_day(company)
    imported, _ = import_statement(
        owner,
        company.pk,
        account_id=alternate.pk,
        client_token=uuid.uuid4(),
        reference="Withdrawal statement",
        starts_on=today,
        ends_on=today,
        opening_balance="0",
        closing_balance="-18.5",
        lines=[{"entry_date": today, "reference": "WIRE", "amount": "-18.5"}],
    )
    line = imported.lines.get()
    book = JournalLine.objects.filter(
        journal__in=[row.journal for row in rows], account_id=alternate.pk
    )
    assert book.count() == 3
    match_group(
        owner,
        company.pk,
        imported.pk,
        line.pk,
        expected_version=line.version,
        journal_line_ids=[row.pk for row in book],
    )
    line.refresh_from_db()
    assert line.group_matches.count() == 3

    body = {
        "client_token": str(uuid.uuid4()),
        "supplier_id": str(order.supplier_id),
        "reference": "api-bank",
        "allocations": allocation(bills[:2], ("1", "2")),
        "bank_account_id": str(alternate.pk),
    }
    response = client.post(prefix_for(company) + "payments/allocated/", body, format="json")
    assert response.status_code == 201, response.data
    assert {row["bank_account_id"] for row in response.json()["results"]} == {str(alternate.pk)}


@pytest.mark.django_db(transaction=True)
def test_postgres_runtime_role_can_allocate_a_payment(world, runtime_role):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL verification only.")
    state, _, bills = three_bills(world)
    owner, company, *_ = state
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        rows, created = pay_many(owner, company.pk, **values(state, bills))
        assert created and len(rows) == 3
        assert runtime_role_is_safe()
    with tenant_scope(owner, company.tenant_id):
        assert payments(company).count() == 3
        with pytest.raises(LedgerConflict):
            pay_many(owner, company.pk, **values(state, bills[:2], reference="PAY-1"))
        # The database guard still refuses a duplicate reference outside the shared allocation.
        setup = rows[0].setup
        ledger = rows[0].journal.ledger
        posting_date = company_day(company)
        for token in (None, uuid.uuid4()):
            row = payment_entry(
                company,
                ledger,
                setup,
                PayableEntry.objects.filter(company=company),
                posting_date,
                bills[0].pk,
                "PAY-1",
                Decimal("1"),
                "",
                owner,
                unique_reference=False,
            )
            row.client_token, row.creation_hash = uuid.uuid4(), "x" * 64
            row.allocation_token = token
            with pytest.raises(IntegrityError, match="already posted"), transaction.atomic():
                write_entry(owner, company, ledger, posting_date, row)
        assert payments(company).count() == 3


def guard_digest(cursor):
    cursor.execute(
        "SELECT md5(pg_get_functiondef('public.acct_payable_entry_fn()'::regprocedure)),"
        " pg_get_functiondef('public.acct_payable_entry_fn()'::regprocedure)"
    )
    return cursor.fetchone()


@pytest.mark.django_db(transaction=True)
def test_postgres_migration_round_trip_restores_the_exact_guard():
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL verification only.")
    shared = importlib.import_module("accounting.migrations.0042_payment_allocations")
    previous = [("accounting", "0041_settlement_account_mapping_guards")]
    latest = [("accounting", "0042_payment_allocations")]
    try:
        with connection.cursor() as cursor:
            current_md5, current = guard_digest(cursor)
        assert current.count(shared.GROUPED) == 1 and shared.PLAIN not in current.replace(
            shared.GROUPED, ""
        )
        MigrationExecutor(connection).migrate(previous)
        with connection.cursor() as cursor:
            restored_md5, restored = guard_digest(cursor)
        assert restored.count(shared.PLAIN) == 1 and "allocation_token" not in restored
        assert restored == current.replace(shared.GROUPED, shared.PLAIN)
        MigrationExecutor(connection).migrate(latest)
        with connection.cursor() as cursor:
            assert guard_digest(cursor)[0] == current_md5
        MigrationExecutor(connection).migrate(previous)
        with connection.cursor() as cursor:
            assert guard_digest(cursor)[0] == restored_md5
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
