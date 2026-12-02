import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from accounting.banking import (
    clear_group,
    import_statement,
    match_group,
    match_line,
    resolve,
)
from accounting.models import BankLineMatch, BankStatement, BankStatementLine
from accounting.services import LedgerConflict, save_journal
from foundation.models import AuditEvent, CompanyRole, Membership
from foundation.tenancy import _database_scope, tenant_scope

from .test_accounting import DAY, setup
from .test_bank_reconciliation import body_for, movement, path_for, post_book

pytestmark = pytest.mark.django_db


def open_statement(state, amounts, opening="0"):
    owner, _, company, _, _, _, client = state
    closing = Decimal(opening) + sum(Decimal(str(a)) for a in amounts)
    body = body_for(state, opening, str(closing), [movement(a) for a in amounts])
    response = client.post(path_for(company), body, format="json")
    assert response.status_code == 201, response.data
    statement = BankStatement.objects.get(pk=response.data["id"])
    return statement, list(statement.lines.all())


def group_path(state, statement, line):
    return path_for(state[2]) + f"{statement.pk}/lines/{line.pk}/group-match/"


def post_group(state, statement, line, rows, version=None):
    return state[6].post(
        group_path(state, statement, line),
        {
            "expected_version": version or BankStatementLine.objects.get(pk=line.pk).version,
            "journal_line_ids": [str(row.pk) for row in rows],
        },
        format="json",
    )


def clear_path(state, statement, line):
    return group_path(state, statement, line) + "clear/"


def draft_book(state, amount):
    owner, _, company, _, _, (bank, equity), _ = state
    value = str(abs(amount))
    debit, credit = (value, "0") if amount > 0 else ("0", value)
    body = {
        "entry_date": DAY,
        "description": "Unposted",
        "reference": "DRAFT",
        "lines": [
            {"account_id": str(bank.pk), "debit": debit, "credit": credit, "memo": ""},
            {"account_id": str(equity.pk), "debit": credit, "credit": debit, "memo": ""},
        ],
    }
    row, _ = save_journal(owner, company.pk, body, client_token=uuid.uuid4())
    return row.lines.get(account=bank)


def test_group_matches_deposit_then_closes_and_hides_used_lines(world):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, client = state
    receipts = [post_book(state, amount, reference="R") for amount in (10, 20, 30)]
    single = post_book(state, 10, reference="S")
    statement, (deposit, small) = open_statement(state, [60, 10])
    assert client.get(path_for(company) + f"{statement.pk}/lines/{small.pk}/").data["count"] == 2
    response = post_group(state, statement, deposit, receipts)
    assert response.status_code == 200, response.data
    body = response.json()
    assert body["version"] == 2 and body["match_kind"] == "group"
    assert body["journal_line_id"] is None
    assert sorted(row["amount"] for row in body["group_matches"]) == [
        "10.0000",
        "20.0000",
        "30.0000",
    ]
    event = AuditEvent.objects.get(company=company, action="accounting.bank_group_matched")
    assert event.object_id == str(deposit.pk) and len(event.metadata["journal_lines"]) == 3
    candidates = client.get(path_for(company) + f"{statement.pk}/lines/{small.pk}/").data
    assert [row["id"] for row in candidates["results"]] == [str(single.pk)]
    listed = client.get(path_for(company) + f"{statement.pk}/lines/").data["results"]
    assert [row["match_kind"] for row in listed] == ["group", "none"]
    assert (
        client.get(path_for(company) + f"{statement.pk}/").data["statement"]["matched_count"] == 1
    )
    match_line(
        owner, company.pk, statement.pk, small.pk, expected_version=1, journal_line_id=single.pk
    )
    closed = client.post(
        path_for(company) + f"{statement.pk}/resolve/", {"action": "close"}, format="json"
    )
    assert closed.status_code == 200, closed.data
    detail = client.get(path_for(company) + f"{statement.pk}/").data
    assert (detail["book_balance"], detail["outstanding"], detail["difference"]) == (
        "70.0000",
        "0.0000",
        "0.0000",
    )
    assert detail["statement"]["matched_count"] == 2


def test_group_rejections(world):
    state = setup(world, independent=False)
    owner, reader, company, _, _, (bank, equity), client = state
    rows = [post_book(state, amount) for amount in (10, 20, 30)]
    statement, (deposit, other, third, fourth) = open_statement(state, [60, 5, 30, 30])
    ok = post_group
    assert ok(state, statement, deposit, rows[:2]).status_code == 409
    assert ok(state, statement, deposit, rows[:1]).status_code == 400
    assert ok(state, statement, deposit, rows + rows[:1]).status_code == 400
    with pytest.raises(ValidationError):
        match_group(
            owner,
            company.pk,
            statement.pk,
            deposit.pk,
            expected_version=1,
            journal_line_ids=[uuid.uuid4() for _ in range(51)],
        )
    assert (
        client.post(
            group_path(state, statement, deposit),
            {"expected_version": 1, "journal_line_ids": [str(uuid.uuid4()) for _ in range(51)]},
            format="json",
        ).status_code
        == 400
    )
    outflow = post_book(state, -10)
    foreign = outflow.journal.lines.get(account=equity)
    assert foreign.debit == 10  # sums to 60 with rows[1] and rows[2], but is in another account
    assert ok(state, statement, deposit, [rows[1], rows[2], foreign]).status_code == 409
    assert ok(state, statement, deposit, rows, version=7).status_code == 409
    draft = draft_book(state, 30)
    assert ok(state, statement, deposit, [rows[0], rows[1], draft]).status_code == 409
    client.force_login(reader)
    assert ok(state, statement, deposit, rows).status_code == 403
    client.force_login(owner)
    assert ok(state, statement, deposit, rows).status_code == 200
    # Already in another group (equal sums), and re-matching a line without clearing.
    pair = [post_book(state, 10), post_book(state, 20)]
    assert ok(state, statement, third, pair).status_code == 200
    assert ok(state, statement, fourth, pair).status_code == 409
    assert ok(state, statement, deposit, rows).status_code == 409
    # A ledger line that is single-matched elsewhere cannot join a group.
    extra, fill = post_book(state, 5), post_book(state, 25)
    match_line(
        owner, company.pk, statement.pk, other.pk, expected_version=1, journal_line_id=extra.pk
    )
    clear = clear_path(state, statement, deposit)
    assert client.post(clear, {"expected_version": 2}, format="json").status_code == 200
    assert ok(state, statement, deposit, [extra, fill, rows[2]]).status_code == 409
    assert ok(state, statement, deposit, rows).status_code == 200
    client.force_login(reader)
    assert client.post(clear, {"expected_version": 4}, format="json").status_code == 403
    client.force_login(owner)
    assert client.post(clear, {"expected_version": 4}, format="json").status_code == 200


def test_group_requires_window_and_open_statement(world):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, client = state
    earlier = post_book(state, 30, DAY - timedelta(days=1))
    inside = [post_book(state, 20), post_book(state, 30)]
    statement, (deposit,) = open_statement(state, [50], opening="30")
    assert post_group(state, statement, deposit, [earlier, inside[0]]).status_code == 409
    later = post_book(state, 30, DAY + timedelta(days=1))
    assert post_group(state, statement, deposit, [later, post_book(state, 20)]).status_code == 409
    assert post_group(state, statement, deposit, inside).status_code == 200
    assert (
        client.post(
            clear_path(state, statement, deposit), {"expected_version": 2}, format="json"
        ).status_code
        == 200
    )
    assert post_group(state, statement, deposit, inside).status_code == 200
    closed = client.post(
        path_for(company) + f"{statement.pk}/resolve/", {"action": "close"}, format="json"
    )
    assert closed.status_code == 200, closed.data
    assert (
        client.post(
            clear_path(state, statement, deposit), {"expected_version": 4}, format="json"
        ).status_code
        == 409
    )
    assert post_group(state, statement, deposit, inside, version=4).status_code == 409


def test_single_match_rejects_ledger_line_already_grouped(world):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, _ = state
    rows = [post_book(state, 10), post_book(state, 20)]
    statement, (deposit, small) = open_statement(state, [30, 10])
    assert post_group(state, statement, deposit, rows).status_code == 200
    with pytest.raises(LedgerConflict):
        match_line(
            owner,
            company.pk,
            statement.pk,
            small.pk,
            expected_version=1,
            journal_line_id=rows[0].pk,
        )
    with pytest.raises(LedgerConflict):
        match_line(
            owner,
            company.pk,
            statement.pk,
            deposit.pk,
            expected_version=2,
            journal_line_id=rows[0].pk,
        )


def test_clear_group_releases_lines_and_void_releases_groups(world):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, client = state
    rows = [post_book(state, 10), post_book(state, 20)]
    statement, (deposit,) = open_statement(state, [30])
    assert (
        client.post(
            clear_path(state, statement, deposit), {"expected_version": 1}, format="json"
        ).status_code
        == 409
    )
    assert post_group(state, statement, deposit, rows).status_code == 200
    cleared = client.post(
        clear_path(state, statement, deposit), {"expected_version": 2}, format="json"
    )
    assert cleared.status_code == 200, cleared.data
    assert cleared.json()["match_kind"] == "none" and cleared.json()["version"] == 3
    assert not BankLineMatch.objects.exists()
    assert AuditEvent.objects.filter(action="accounting.bank_group_cleared").count() == 1
    assert post_group(state, statement, deposit, rows).status_code == 200
    voided = client.post(
        path_for(company) + f"{statement.pk}/resolve/",
        {"action": "void", "reason": "Wrong file"},
        format="json",
    )
    assert voided.status_code == 200, voided.data
    assert not BankLineMatch.objects.exists()
    assert post_group(state, statement, deposit, rows, version=5).status_code == 409
    assert BankStatementLine.objects.get(pk=deposit.pk).version == 5
    replacement, (new_deposit,) = open_statement(state, [30])
    assert post_group(state, replacement, new_deposit, rows).status_code == 200


def test_group_with_mixed_signs_sums_exactly(world):
    state = setup(world, independent=False)
    deposit_row, reversed_row = post_book(state, 80), post_book(state, -20)
    third = post_book(state, 5)
    statement, (deposit,) = open_statement(state, [60])
    assert post_group(state, statement, deposit, [deposit_row, third]).status_code == 409
    response = post_group(state, statement, deposit, [deposit_row, reversed_row])
    assert response.status_code == 200, response.data
    assert sorted(row["amount"] for row in response.json()["group_matches"]) == [
        "-20.0000",
        "80.0000",
    ]


def test_group_matching_needs_reconcile_grant(world):
    state = setup(world, independent=False)
    owner, reader, company, _, _, _, client = state
    rows = [post_book(state, 10), post_book(state, 20)]
    statement, (deposit,) = open_statement(state, [30])
    role = CompanyRole.objects.create(
        company=company, name="Finance read", permissions=["finance.read"]
    )
    Membership.objects.filter(company=company, user=reader).update(custom_role=role)
    client.force_login(reader)
    assert post_group(state, statement, deposit, rows).status_code == 403


@pytest.mark.django_db(transaction=True)
def test_postgres_group_guards_rls_and_runtime_role(world, runtime_role):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, _ = state
    rows = [post_book(state, 10), post_book(state, 20), post_book(state, 5)]
    spare = post_book(state, 7)
    body = body_for(state, "0", "42", [movement(30), movement(5), movement(7)])
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        statement, _ = import_statement(owner, company.pk, **body)
        deposit, small, seven = statement.lines.all()
        match_line(
            owner,
            company.pk,
            statement.pk,
            small.pk,
            expected_version=1,
            journal_line_id=rows[2].pk,
        )
        match_line(
            owner, company.pk, statement.pk, seven.pk, expected_version=1, journal_line_id=spare.pk
        )
        # Raw inserts: a single-matched ledger line, then a group on a single-matched bank line.
        for line, journal_line in [(deposit, rows[2]), (small, rows[0])]:
            with pytest.raises(IntegrityError, match="Grouped match"), transaction.atomic():
                BankLineMatch.objects.create(
                    company=company,
                    statement_line=line,
                    journal_line=journal_line,
                    created_by=owner,
                )
        group = match_group(
            owner,
            company.pk,
            statement.pk,
            deposit.pk,
            expected_version=1,
            journal_line_ids=[rows[0].pk, rows[1].pk],
        )
        assert group.version == 2
        member = BankLineMatch.objects.first()
        with pytest.raises(IntegrityError, match="not changed"), transaction.atomic():
            BankLineMatch.objects.filter(pk=member.pk).update(created_by=owner)
        with pytest.raises(IntegrityError, match="already in a grouped"), transaction.atomic():
            BankStatementLine.objects.filter(pk=seven.pk).update(journal_line=rows[0], version=3)
        with _database_scope(None):
            assert not BankLineMatch.all_objects.exists()
        with _database_scope(uuid.uuid4()):
            assert not BankLineMatch.all_objects.exists()
        clear_group(owner, company.pk, statement.pk, deposit.pk, expected_version=2)
        assert not BankLineMatch.objects.exists()
        match_group(
            owner,
            company.pk,
            statement.pk,
            deposit.pk,
            expected_version=3,
            journal_line_ids=[rows[0].pk, rows[1].pk],
        )
        resolve(owner, company.pk, statement.pk)
        statement.refresh_from_db()
        assert statement.status == "closed"
        # The closed statement now refuses direct inserts and deletes.
        with pytest.raises(IntegrityError, match="Grouped match"), transaction.atomic():
            BankLineMatch.objects.create(
                company=company, statement_line=small, journal_line=spare, created_by=owner
            )
        with pytest.raises(IntegrityError, match="open statement"), transaction.atomic():
            BankLineMatch.objects.filter(pk=BankLineMatch.objects.first().pk).delete()
    assert BankLineMatch.objects.count() == 2
