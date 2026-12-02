import uuid
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from accounting.banking import (
    clear_group,
    clear_split,
    import_statement,
    match_group,
    match_line,
    match_split,
    resolve,
)
from accounting.models import BankLineMatch, BankStatement, BankStatementLine
from accounting.services import LedgerConflict
from foundation.models import AuditEvent, CompanyRole, Membership
from foundation.tenancy import _database_scope, tenant_scope

from .test_accounting import DAY, setup
from .test_bank_group_matching import (
    draft_book,
    open_statement,
    post_group,
)
from .test_bank_reconciliation import body_for, movement, path_for, post_book

pytestmark = pytest.mark.django_db


def version_of(line):
    return BankStatementLine.objects.get(pk=line.pk).version


def split_path(state, statement):
    return path_for(state[2]) + f"{statement.pk}/split-match/"


def split_body(entry, lines, versions=None):
    return {
        "journal_line_id": str(entry.pk),
        "lines": [
            {
                "line_id": str(line.pk),
                "expected_version": versions[index] if versions else version_of(line),
            }
            for index, line in enumerate(lines)
        ],
    }


def post_split(state, statement, entry, lines, versions=None):
    return state[6].post(
        split_path(state, statement), split_body(entry, lines, versions), format="json"
    )


def clear_split_api(state, statement, entry, lines, versions=None):
    return state[6].post(
        split_path(state, statement) + "clear/", split_body(entry, lines, versions), format="json"
    )


def close(state, statement):
    return state[6].post(
        path_for(state[2]) + f"{statement.pk}/resolve/", {"action": "close"}, format="json"
    )


def test_split_matches_two_and_three_lines_then_closes(world):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, client = state
    first, second = post_book(state, 60, reference="A"), post_book(state, 90, reference="B")
    single = post_book(state, 60, reference="S")
    statement, lines = open_statement(state, [20, 40, 60, 10, 30, 50])
    twenty, forty, sixty, ten, thirty, fifty = lines
    detail = path_for(company) + f"{statement.pk}/lines/{sixty.pk}/"
    assert {row["id"] for row in client.get(detail).data["results"]} == {
        str(first.pk),
        str(single.pk),
    }
    response = post_split(state, statement, first, [twenty, forty])
    assert response.status_code == 200, response.data
    rows = response.json()
    assert [row["match_kind"] for row in rows] == ["split", "split"]
    assert [row["version"] for row in rows] == [2, 2]
    assert all(row["journal_line_id"] is None and row["group_matches"] == [] for row in rows)
    assert rows[0]["split_match"] == {
        "journal_line_id": str(first.pk),
        "journal_id": str(first.journal_id),
        "journal_number": first.journal.__class__.objects.get(pk=first.journal_id).number,
        "entry_date": DAY.isoformat(),
        "amount": "60.0000",
        "line_count": 2,
    }
    three = post_split(state, statement, second, [ten, thirty, fifty])
    assert three.status_code == 200, three.data
    assert {row["split_match"]["line_count"] for row in three.json()} == {3}
    events = AuditEvent.objects.filter(company=company, action="bank.split_matched")
    assert events.count() == 2
    assert {len(event.metadata["statement_lines"]) for event in events} == {2, 3}
    assert {row["id"] for row in client.get(detail).data["results"]} == {str(single.pk)}
    listed = client.get(path_for(company) + f"{statement.pk}/lines/").data["results"]
    assert [row["match_kind"] for row in listed] == ["split"] * 2 + ["none"] + ["split"] * 3
    assert (
        client.get(path_for(company) + f"{statement.pk}/").data["statement"]["matched_count"] == 5
    )
    match_line(
        owner, company.pk, statement.pk, sixty.pk, expected_version=1, journal_line_id=single.pk
    )
    closed = close(state, statement)
    assert closed.status_code == 200, closed.data
    detail_body = client.get(path_for(company) + f"{statement.pk}/").data
    assert (detail_body["book_balance"], detail_body["outstanding"]) == ("210.0000", "0.0000")
    assert detail_body["difference"] == "0.0000"
    assert detail_body["statement"]["matched_count"] == 6


def test_split_rejections(world):
    state = setup(world, independent=False)
    owner, reader, company, _, _, (bank, equity), client = state
    ledger = post_book(state, 60)
    statement, (a, b, c, d, e) = open_statement(state, [20, 40, 25, 35, 10])
    assert post_split(state, statement, ledger, [a, c]).status_code == 409  # sum mismatch
    assert post_split(state, statement, ledger, [a]).status_code == 400
    assert post_split(state, statement, ledger, [a, a]).status_code == 400
    many = [{"line_id": str(uuid.uuid4()), "expected_version": 1} for _ in range(51)]
    body = {"journal_line_id": str(ledger.pk), "lines": many}
    assert client.post(split_path(state, statement), body, format="json").status_code == 400
    with pytest.raises(ValidationError):
        match_split(owner, company.pk, statement.pk, ledger.pk, lines=many)
    with pytest.raises(ValidationError):
        match_split(owner, company.pk, statement.pk, ledger.pk, lines="nope")
    assert post_split(state, statement, ledger, [a, b], versions=[9, 1]).status_code == 409
    # Not found: unknown line ids, a ledger line from the wrong account, an unposted line.
    ghost = BankStatementLine(pk=uuid.uuid4())
    assert post_split(state, statement, ledger, [a, ghost], versions=[1, 1]).status_code == 404
    outflow = post_book(state, -60)
    foreign = outflow.journal.lines.get(account=equity)
    assert foreign.debit == 60
    assert post_split(state, statement, foreign, [a, b]).status_code == 409
    assert post_split(state, statement, draft_book(state, 60), [a, b]).status_code == 409
    # Outside the eligible window.
    assert (
        post_split(state, statement, post_book(state, 60, DAY + timedelta(days=1)), [a, b])
    ).status_code == 409
    client.force_login(reader)
    assert post_split(state, statement, ledger, [a, b]).status_code == 403
    client.force_login(owner)
    assert post_split(state, statement, ledger, [a, b]).status_code == 200
    # Bank lines already split-matched, or ledger line already split-matched.
    other = post_book(state, 60)
    assert post_split(state, statement, other, [a, b]).status_code == 409
    assert post_split(state, statement, ledger, [c, d]).status_code == 409
    # Bank line single-matched / grouped.
    five = post_book(state, 25)
    match_line(owner, company.pk, statement.pk, c.pk, expected_version=1, journal_line_id=five.pk)
    assert post_split(state, statement, other, [c, d]).status_code == 409
    pair = [post_book(state, 4), post_book(state, 6)]
    assert post_group(state, statement, e, pair).status_code == 200
    assert post_split(state, statement, other, [d, e]).status_code == 409
    # A single-matched or grouped ledger line cannot be split.
    assert post_split(state, statement, five, [c, d]).status_code == 409
    assert post_split(state, statement, pair[0], [d, e]).status_code == 409
    assert BankLineMatch.objects.count() == 4


def test_split_rejects_dates_before_the_statement_and_foreign_statements(world):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, client = state
    earlier = post_book(state, 30, DAY - timedelta(days=1))
    ledger = post_book(state, 50)
    statement, (a, b) = open_statement(state, [20, 30], opening="30")
    assert post_split(state, statement, earlier, [a, b]).status_code == 409
    resolved = client.post(
        path_for(company) + f"{statement.pk}/resolve/",
        {"action": "void", "reason": "Wrong file"},
        format="json",
    )
    assert resolved.status_code == 200, resolved.data
    replacement, (c, d) = open_statement(state, [20, 30], opening="30")
    assert post_split(state, replacement, ledger, [a, b], versions=[2, 2]).status_code == 404
    assert post_split(state, replacement, ledger, [a, c], versions=[2, 1]).status_code == 404
    assert post_split(state, replacement, ledger, [c, d]).status_code == 200
    assert close(state, replacement).status_code == 200
    # Closed statements keep their matches.
    assert post_split(state, replacement, ledger, [c, d], versions=[2, 2]).status_code == 409
    assert clear_split_api(state, replacement, ledger, [c, d], versions=[2, 2]).status_code == 409
    assert BankStatement.objects.get(pk=replacement.pk).status == "closed"


def test_split_needs_reconcile_grant(world):
    state = setup(world, independent=False)
    owner, reader, company, _, _, _, client = state
    ledger = post_book(state, 30)
    statement, (a, b) = open_statement(state, [10, 20])
    role = CompanyRole.objects.create(
        company=company, name="Finance read", permissions=["finance.read"]
    )
    Membership.objects.filter(company=company, user=reader).update(custom_role=role)
    client.force_login(reader)
    assert post_split(state, statement, ledger, [a, b]).status_code == 403
    client.force_login(owner)
    assert post_split(state, statement, ledger, [a, b]).status_code == 200
    client.force_login(reader)
    assert clear_split_api(state, statement, ledger, [a, b], versions=[2, 2]).status_code == 403


def test_clear_split_needs_the_exact_set_and_void_releases(world):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, client = state
    ledger = post_book(state, 60)
    statement, (a, b, c) = open_statement(state, [10, 20, 30])
    assert clear_split_api(state, statement, ledger, [a, b]).status_code == 409  # not matched
    assert post_split(state, statement, ledger, [a, b, c]).status_code == 200
    assert clear_split_api(state, statement, ledger, [a, b]).status_code == 409  # partial
    assert (
        clear_split_api(state, statement, ledger, [a, b, c], versions=[2, 2, 1]).status_code == 409
    )
    assert clear_split_api(state, statement, ledger, [a]).status_code == 400
    assert BankLineMatch.objects.count() == 3
    # Group clearing and single matching cannot dismantle a split.
    with pytest.raises(LedgerConflict):
        clear_group(owner, company.pk, statement.pk, a.pk, expected_version=2)
    with pytest.raises(LedgerConflict):
        match_line(
            owner, company.pk, statement.pk, a.pk, expected_version=2, journal_line_id=ledger.pk
        )
    cleared = clear_split_api(state, statement, ledger, [c, a, b])
    assert cleared.status_code == 200, cleared.data
    assert {row["match_kind"] for row in cleared.json()} == {"none"}
    assert {row["version"] for row in cleared.json()} == {3}
    assert not BankLineMatch.objects.exists()
    assert AuditEvent.objects.filter(action="bank.split_cleared").count() == 1
    assert post_split(state, statement, ledger, [a, b, c]).status_code == 200
    voided = client.post(
        path_for(company) + f"{statement.pk}/resolve/",
        {"action": "void", "reason": "Wrong file"},
        format="json",
    )
    assert voided.status_code == 200, voided.data
    assert not BankLineMatch.objects.exists()
    assert {version_of(line) for line in (a, b, c)} == {5}
    assert post_split(state, statement, ledger, [a, b, c], versions=[5, 5, 5]).status_code == 409
    replacement, (x, y, z) = open_statement(state, [10, 20, 30])
    assert post_split(state, replacement, ledger, [x, y, z]).status_code == 200


def test_single_and_group_matching_reject_a_split_ledger_line(world):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, client = state
    ledger = post_book(state, 30)
    filler = post_book(state, 5)
    statement, (a, b, c, _) = open_statement(state, [10, 20, 30, 5])
    assert post_split(state, statement, ledger, [a, b]).status_code == 200
    with pytest.raises(LedgerConflict):
        match_line(
            owner, company.pk, statement.pk, c.pk, expected_version=1, journal_line_id=ledger.pk
        )
    with pytest.raises(LedgerConflict):
        match_group(
            owner,
            company.pk,
            statement.pk,
            c.pk,
            expected_version=1,
            journal_line_ids=[ledger.pk, filler.pk],
        )
    assert post_group(state, statement, c, [ledger, filler]).status_code == 409
    # Split bank lines cannot be single- or group-matched.
    with pytest.raises(LedgerConflict):
        match_line(
            owner, company.pk, statement.pk, a.pk, expected_version=2, journal_line_id=filler.pk
        )
    assert post_group(state, statement, a, [filler, post_book(state, 5)]).status_code == 409
    candidates = client.get(path_for(company) + f"{statement.pk}/lines/{c.pk}/").data["results"]
    assert str(ledger.pk) not in {row["id"] for row in candidates}


def test_group_and_split_coexist_on_one_statement(world):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, client = state
    parts = [post_book(state, amount) for amount in (10, 20, 30)]
    ledger = post_book(state, 40)
    statement, (deposit, x, y) = open_statement(state, [60, 15, 25])
    assert post_group(state, statement, deposit, parts).status_code == 200
    assert post_split(state, statement, ledger, [x, y]).status_code == 200
    listed = client.get(path_for(company) + f"{statement.pk}/lines/").data["results"]
    assert [row["match_kind"] for row in listed] == ["group", "split", "split"]
    assert listed[0]["split_match"] is None
    assert [len(row["group_matches"]) for row in listed] == [3, 0, 0]
    assert close(state, statement).status_code == 200
    detail = client.get(path_for(company) + f"{statement.pk}/").data
    assert (detail["book_balance"], detail["outstanding"]) == ("100.0000", "0.0000")
    assert BankLineMatch.objects.count() == 5


@pytest.mark.django_db(transaction=True)
def test_postgres_split_guards_rls_and_runtime_role(world, runtime_role):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, _ = state
    big, spare, g1, g2, extra = (post_book(state, amount) for amount in (30, 7, 12, 18, 5))
    body = body_for(state, "0", "72", [movement(amount) for amount in (10, 20, 7, 30, 5)])
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        statement, _ = import_statement(owner, company.pk, **body)
        a, b, c, d, e = statement.lines.all()
        rows = match_split(
            owner,
            company.pk,
            statement.pk,
            big.pk,
            lines=[
                {"line_id": a.pk, "expected_version": 1},
                {"line_id": b.pk, "expected_version": 1},
            ],
        )
        assert [row.version for row in rows] == [2, 2]
        match_line(
            owner, company.pk, statement.pk, c.pk, expected_version=1, journal_line_id=spare.pk
        )
        match_line(
            owner, company.pk, statement.pk, e.pk, expected_version=1, journal_line_id=extra.pk
        )
        match_group(
            owner,
            company.pk,
            statement.pk,
            d.pk,
            expected_version=1,
            journal_line_ids=[g1.pk, g2.pk],
        )
        make = BankLineMatch.objects.create
        # Raw inserts that break the invariants are rejected by the database guard.
        cases = [
            (d, spare, "Grouped match"),  # single-matched ledger line
            (a, g1, "cannot share"),  # split bank line cannot also be grouped
            (d, big, "cannot share"),  # grouped bank line cannot join a split
            (b, big, "cannot share"),  # the pair already exists
        ]
        for line, entry, message in cases:
            with pytest.raises(IntegrityError, match=message), transaction.atomic():
                make(company=company, statement_line=line, journal_line=entry, created_by=owner)
        with pytest.raises(IntegrityError, match="Grouped matches need"), transaction.atomic():
            make(company=company, statement_line=c, journal_line=g1, created_by=owner)
        with pytest.raises(IntegrityError, match="already in a grouped"), transaction.atomic():
            BankStatementLine.objects.filter(pk=e.pk).update(journal_line=big, version=3)
        with _database_scope(None):
            assert not BankLineMatch.all_objects.exists()
        with _database_scope(uuid.uuid4()):
            assert not BankLineMatch.all_objects.exists()
        cleared = clear_split(
            owner,
            company.pk,
            statement.pk,
            big.pk,
            lines=[
                {"line_id": a.pk, "expected_version": 2},
                {"line_id": b.pk, "expected_version": 2},
            ],
        )
        assert [row.version for row in cleared] == [3, 3]
        match_split(
            owner,
            company.pk,
            statement.pk,
            big.pk,
            lines=[
                {"line_id": a.pk, "expected_version": 3},
                {"line_id": b.pk, "expected_version": 3},
            ],
        )
        resolve(owner, company.pk, statement.pk)
        statement.refresh_from_db()
        assert statement.status == "closed"
        assert (statement.book_balance, statement.outstanding) == (72, 0)
        with pytest.raises(IntegrityError, match="Grouped match"), transaction.atomic():
            make(company=company, statement_line=a, journal_line=g1, created_by=owner)
        with pytest.raises(IntegrityError, match="open statement"), transaction.atomic():
            BankLineMatch.objects.filter(statement_line=a).delete()
    assert BankLineMatch.objects.count() == 4


@pytest.mark.django_db(transaction=True)
def test_postgres_split_sums_must_balance_before_closing(world, runtime_role):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, _ = state
    first, second = post_book(state, 30), post_book(state, 20)
    body = body_for(state, "0", "50", [movement(amount) for amount in (10, 20, 5, 10, 5)])
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        statement, _ = import_statement(owner, company.pk, **body)
        a, b, e, x, y = statement.lines.all()
        # Over- and under-matched splits that cancel in total still break the per-ledger-line sum.
        for line, entry in [(a, first), (b, first), (e, first), (x, second), (y, second)]:
            BankLineMatch.objects.create(
                company=company, statement_line=line, journal_line=entry, created_by=owner
            )
        with pytest.raises(IntegrityError, match="do not reconcile"), transaction.atomic():
            resolve(owner, company.pk, statement.pk)
        assert BankLineMatch.objects.count() == 5
        statement.refresh_from_db()
        assert statement.status == "open"


@pytest.mark.django_db(transaction=True)
def test_postgres_split_stays_on_one_statement(world, runtime_role):
    state = setup(world, independent=False)
    owner, _, company, _, _, _, _ = state
    ledger = post_book(state, 30)
    body = body_for(state, "0", "30", [movement(10), movement(20)])
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        statement, _ = import_statement(owner, company.pk, **body)
        a, b = statement.lines.all()
        lines = [{"line_id": row.pk, "expected_version": 1} for row in (a, b)]
        match_split(owner, company.pk, statement.pk, ledger.pk, lines=lines)
        resolve(owner, company.pk, statement.pk)
        later = body_for(state, "30", "40", [movement(10, date=DAY + timedelta(days=1))])
        later.update(starts_on=DAY + timedelta(days=1), ends_on=DAY + timedelta(days=1))
        follow_up, _ = import_statement(owner, company.pk, **later)
        (new_line,) = follow_up.lines.all()
        with pytest.raises(IntegrityError, match="one statement"), transaction.atomic():
            BankLineMatch.objects.create(
                company=company, statement_line=new_line, journal_line=ledger, created_by=owner
            )
