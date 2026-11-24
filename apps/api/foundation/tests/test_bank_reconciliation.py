import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, connections, transaction
from django.test import override_settings

from accounting.banking import import_statement, match_line
from accounting.models import BankStatement, BankStatementLine
from accounting.services import LedgerConflict, post_journal, save_journal
from foundation.access import change_member, save_role
from foundation.models import AuditEvent, CompanyRole, Membership
from foundation.tenancy import _database_scope, tenant_scope

from .test_accounting import DAY, setup

pytestmark = pytest.mark.django_db


def post_book(state, amount, entry_date=DAY, *, reference="GL"):
    owner, _, company, _, _, accounts, _ = state
    value = str(abs(amount))
    debit, credit = (value, "0") if amount > 0 else ("0", value)
    bank, equity = accounts
    body = {
        "entry_date": entry_date,
        "description": "Bank receipt or disbursement",
        "reference": reference,
        "lines": [
            {"account_id": str(bank.pk), "debit": debit, "credit": credit, "memo": ""},
            {"account_id": str(equity.pk), "debit": credit, "credit": debit, "memo": ""},
        ],
    }
    row, _ = save_journal(owner, company.pk, body, client_token=uuid.uuid4())
    post_journal(owner, company.pk, row.pk, 1)
    return row.lines.get(account=bank)


def path_for(company):
    return f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/bank-statements/"


def movement(amount, ref="BNK", date=DAY):
    return {"entry_date": date, "reference": ref, "amount": str(amount)}


def body_for(state, opening="0", closing="0", lines=()):
    return {
        "reference": "January statement",
        "account_id": state[5][0].pk,
        "client_token": uuid.uuid4(),
        "starts_on": DAY,
        "ends_on": DAY,
        "opening_balance": opening,
        "closing_balance": closing,
        "lines": list(lines),
    }


def preview_csv(client, path, csv, *, start=DAY, end=DAY):
    file = SimpleUploadedFile("statement.csv", csv.encode("utf-8-sig"), content_type="text/csv")
    return client.post(path, {"file": file, "starts_on": start, "ends_on": end}, format="multipart")


def test_statement_csv_previews_signed_transactions_before_validated_import(world):
    state = setup(world, independent=False)
    _, _, company, _, _, _, client = state
    path = path_for(company)
    csv_path = path + "csv/"
    template = client.get(csv_path)
    assert template.status_code == 200
    assert template.content.decode().strip() == "entry_date,reference,amount"
    csv = f'entry_date,reference,amount\n{DAY},"Deposit, branch A",25.50\n{DAY},Transfer,-10\n'
    response = preview_csv(client, csv_path, csv)
    assert response.status_code == 200, response.data
    preview = response.json()
    assert preview["rows"] == 2 and preview["issues"] == []
    assert preview["net_movement"] == "15.5000"
    assert preview["lines"] == [
        movement("25.5000", "Deposit, branch A", str(DAY)),
        movement("-10.0000", "Transfer", str(DAY)),
    ]
    assert not BankStatement.objects.exists()
    bad = client.post(path, body_for(state, "0", "15", preview["lines"]), format="json")
    assert bad.status_code == 400
    assert not BankStatementLine.objects.exists()
    posted = client.post(path, body_for(state, "0", "15.50", preview["lines"]), format="json")
    assert posted.status_code == 201, posted.data
    assert list(BankStatementLine.objects.values_list("amount", flat=True)) == [
        Decimal("25.50"),
        Decimal("-10"),
    ]


def test_statement_csv_checks_file_dates_amounts_and_permissions(world):
    owner, reader, company, _, _, _, client = setup(world, independent=False)
    csv_path = path_for(company) + "csv/"
    csv = (
        "entry_date,reference,amount\n"
        f"{DAY},Deposit,25\n\n"
        f"{DAY - timedelta(days=1)},Earlier deposit,10\n"
        f"{DAY},Excess precision,10.001\n"
        f"{DAY},Zero movement,0\n"
    )
    assert client.get(path_for(world[4]) + "csv/").status_code == 404
    client.force_login(reader)
    assert client.get(csv_path).status_code == 403
    assert preview_csv(client, csv_path, csv).status_code == 403
    role = save_role(owner, company.pk, "Bank importer", ["finance.read", "finance.reconcile"])
    membership = Membership.objects.get(company=company, user=reader)
    change_member(owner, company.pk, membership.pk, "member", role.pk, True)
    with override_settings(ERP_REQUIRE_ADMIN_MFA=True):
        blocked = preview_csv(client, csv_path, csv)
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "mfa_enrollment_required"
    invalid = preview_csv(client, csv_path, csv, start=DAY + timedelta(days=1))
    assert invalid.status_code == 400
    response = preview_csv(client, csv_path, csv)
    assert response.status_code == 200, response.data
    preview = response.json()
    assert preview["rows"] == 4 and preview["lines"] == []
    assert preview["net_movement"] is None
    assert [issue["line"] for issue in preview["issues"]] == [4, 5, 6]
    assert not BankStatement.objects.exists()


def test_exact_bank_matching_skips_ambiguous_dated_and_signed_mismatches(world):
    state = setup(world, independent=False)
    owner, reader, company, _, _, _, client = state
    receipt = post_book(state, 25, reference="RECEIPT")
    withdrawal = post_book(state, -5, reference="WITHDRAWAL")
    for _ in range(2):
        post_book(state, 10, reference="AMBIGUOUS-BOOK")
    post_book(state, 10, reference="AMBIGUOUS-BANK")
    post_book(state, 10, DAY + timedelta(days=1), reference="WRONG-DATE")
    post_book(state, 10, reference="WRONG-SIGN")
    rows = [
        movement(25, "RECEIPT"),
        movement(-5, "WITHDRAWAL"),
        movement(10, "AMBIGUOUS-BOOK"),
        movement(10, "AMBIGUOUS-BANK"),
        movement(10, "AMBIGUOUS-BANK"),
        movement(10, "WRONG-DATE"),
        movement(-10, "WRONG-SIGN"),
    ]
    path = path_for(company)
    data = {**body_for(state, "0", "50", rows), "ends_on": DAY + timedelta(days=1)}
    posted = client.post(path, data, format="json")
    assert posted.status_code == 201, posted.data
    statement = BankStatement.objects.get(pk=posted.data["id"])
    exact = path + f"{statement.pk}/match-exact/"
    client.force_login(reader)
    assert client.post(exact, {}, format="json").status_code == 403
    client.force_login(owner)
    matched = client.post(exact, {}, format="json")
    assert matched.status_code == 200, matched.data
    assert matched.json() == {"matched": 2, "remaining": 5}
    assert list(statement.lines.values_list("journal_line_id", flat=True)) == [
        receipt.pk,
        withdrawal.pk,
        None,
        None,
        None,
        None,
        None,
    ]
    assert list(statement.lines.values_list("version", flat=True)) == [2, 2, 1, 1, 1, 1, 1]
    entries = AuditEvent.objects.filter(
        company=company, action="bank.line_matched", metadata__statement=str(statement.pk)
    )
    assert entries.count() == 2
    assert client.post(exact, {}, format="json").json() == {"matched": 0, "remaining": 5}
    assert entries.count() == 2


@pytest.mark.parametrize("mode", ["saas", "standalone"])
def test_statement_matching_cutoff_and_outstanding_carry(world, settings, mode):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, client = state
    settings.ERP_DEPLOYMENT_MODE = mode
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    path = path_for(company)
    opening = post_book(state, 100, DAY - timedelta(days=1))
    receipt = post_book(state, 25)
    payment = post_book(state, -10)
    carried = post_book(state, -7)
    body = body_for(state, "100", "115", [movement(25, "deposit"), movement(-10, "transfer")])
    result = client.post(path, body, format="json")
    assert result.status_code == 201, result.data
    assert client.post(path, body, format="json").status_code == 200
    statement_path = path + f"{result.data['id']}/"
    lines = client.get(statement_path + "lines/").data["results"]
    resolve_path = statement_path + "resolve/"
    assert client.post(resolve_path, {"action": "close"}, format="json").status_code == 409
    for bank, book in zip(lines, [receipt, payment], strict=True):
        match_path = statement_path + f"lines/{bank['id']}/"
        ids = {row["id"] for row in client.get(match_path).data["results"]}
        assert ids == {str(book.pk)} and str(opening.pk) not in ids
        assert (
            client.post(
                match_path,
                {
                    "expected_version": 1,
                    "journal_line_id": str(carried.pk),
                },
                format="json",
            ).status_code
            == 409
        )
        assert (
            client.post(
                match_path,
                {
                    "expected_version": 1,
                    "journal_line_id": str(book.pk),
                },
                format="json",
            ).status_code
            == 200
        )
        assert (
            client.post(
                match_path,
                {
                    "expected_version": 1,
                    "journal_line_id": None,
                },
                format="json",
            ).status_code
            == 409
        )
    assert client.post(resolve_path, {"action": "close"}, format="json").data["status"] == "closed"
    detail = client.get(statement_path).data
    assert (detail["book_balance"], detail["outstanding"], detail["difference"]) == (
        "108.0000",
        "-7.0000",
        "0.0000",
    )
    next_day = DAY + timedelta(days=1)
    following = {
        **body_for(state, "115", "108", [movement(-7, date=next_day)]),
        "starts_on": next_day,
        "ends_on": next_day,
    }
    next_row = client.post(path, following, format="json")
    assert next_row.status_code == 201, next_row.data
    next_path = path + f"{next_row.data['id']}/"
    carry_line = client.get(next_path + "lines/").data["results"][0]
    command = client.post(
        next_path + f"lines/{carry_line['id']}/",
        {
            "expected_version": 1,
            "journal_line_id": carried.pk,
        },
        format="json",
    )
    assert command.status_code == 200, command.data
    assert (
        client.post(next_path + "resolve/", {"action": "close"}, format="json").status_code == 200
    )
    assert client.get(statement_path).data["outstanding"] == "-7.0000"


def test_statement_validates_import_and_void_releases_matches(world):
    state = setup(world, independent=False)
    owner, reader, company, _, _, _, client = state
    book = post_book(state, 10)
    path = path_for(company)
    good = body_for(state, "0", "10", [movement(10)])
    assert client.post(path, {**good, "closing_balance": "11"}, format="json").status_code == 400
    assert (
        client.post(
            path, {**good, "opening_balance": "1", "closing_balance": "11"}, format="json"
        ).status_code
        == 409
    )
    original = client.post(path, good, format="json")
    assert original.status_code == 201, original.data
    assert (
        client.post(path, {**good, "client_token": uuid.uuid4()}, format="json").status_code == 409
    )
    row = BankStatement.objects.get(pk=original.data["id"])
    movement_row = row.lines.get()
    match_line(
        owner, company.pk, row.pk, movement_row.pk, expected_version=1, journal_line_id=book.pk
    )
    role = CompanyRole.objects.create(
        company=company, name="Finance read", permissions=["finance.read"]
    )
    Membership.objects.filter(company=company, user=reader).update(custom_role=role)
    client.force_login(reader)
    assert client.get(path).status_code == 200
    assert (
        client.post(
            path + f"{row.pk}/resolve/",
            {
                "action": "void",
                "reason": "Bad statement",
            },
            format="json",
        ).status_code
        == 403
    )
    client.force_login(owner)
    assert (
        client.post(
            path + f"{row.pk}/resolve/",
            {
                "action": "void",
                "reason": "Bad statement",
            },
            format="json",
        ).data["status"]
        == "void"
    )
    assert row.lines.get().journal_line_id is None
    replacement = client.post(path, {**good, "client_token": uuid.uuid4()}, format="json")
    assert replacement.status_code == 201, replacement.data


@pytest.mark.django_db(transaction=True)
def test_postgres_statement_guards_and_tenant_scope(world, runtime_role):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, _ = state
    posted = post_book(state, 10)
    body = body_for(state, "0", "21", [movement(10), movement(11)])
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        row, _ = import_statement(owner, company.pk, **body)
        first, second = row.lines.all()
        with pytest.raises(IntegrityError, match="eligible posted ledger"), transaction.atomic():
            BankStatementLine.objects.filter(pk=second.pk).update(journal_line=posted, version=2)
        with pytest.raises(IntegrityError, match="Only the ledger match"), transaction.atomic():
            BankStatementLine.objects.filter(pk=first.pk).update(amount=11)
        with _database_scope(None):
            assert (
                not BankStatement.all_objects.exists()
                and not BankStatementLine.all_objects.exists()
            )
    assert BankStatementLine.objects.count() == 2


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_bank_imports_share_company_lock(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL company lock test")
    state = setup(world, independent=False)
    owner, _, company, _, _, _, _ = state
    gate = Barrier(2)

    def attempt(_):
        try:
            with tenant_scope(owner, company.tenant_id):
                gate.wait(timeout=10)
                import_statement(owner, company.pk, **body_for(state))
                return "posted"
        except LedgerConflict:
            return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == ["conflict", "posted"]
    assert BankStatement.objects.get().closing_balance == Decimal(0)
