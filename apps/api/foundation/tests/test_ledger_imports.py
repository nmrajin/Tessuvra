from datetime import date
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection

from accounting.imports import import_accounts, import_journal
from accounting.models import Account, JournalEntry
from accounting.services import post_journal, save_account
from foundation.models import AuditEvent
from foundation.tenancy import runtime_role_is_safe, tenant_scope

from .test_accounting import setup
from .test_receivables import prefix

pytestmark = pytest.mark.django_db

ACCOUNT_HEADER = "code,name,kind\n"
JOURNAL_HEADER = "account_code,debit,credit,memo\n"


def upload(client, path, text, **fields):
    file = SimpleUploadedFile("rows.csv", text.encode("utf-8"), content_type="text/csv")
    return client.post(path, {"file": file, **fields}, format="multipart")


def account_rows(*codes):
    return [{"code": code, "name": f"Account {code}", "kind": "expense"} for code in codes]


def test_account_template_and_preview_report_each_row_without_writing(world):
    owner, _, company, *_, client = setup(world)
    path = prefix(company) + "accounts/csv/"
    template = client.get(path)
    assert template.status_code == 200
    assert template.content.decode().strip() == "code,name,kind"
    before = Account.objects.count()
    text = (
        ACCOUNT_HEADER
        + "4000,Sales,income\n"
        + "4000,Sales again,income\n"
        + "1000,Bank copy,asset\n"
        + "bad code!,Name,asset\n"
        + "5000,Rent,invented\n"
        + f"6000,{'N' * 161},expense\n"
        + "5100,Utilities,expense\n"
    )
    response = upload(client, path, text)
    assert response.status_code == 200, response.data
    data = response.json()
    assert data["rows"] == 7 and data["valid"] is False
    messages = {(issue["line"], issue["message"]) for issue in data["issues"]}
    assert (3, "This account code already appears earlier in the file.") in messages
    assert (4, "This account code already exists in the company.") in messages
    assert any(line == 5 and "letters, digits" in message for line, message in messages)
    assert any(line == 6 and message.startswith("kind") for line, message in messages)
    assert any(line == 7 and message.startswith("name") for line, message in messages)
    assert [row["errors"] for row in data["accounts"] if row["line"] in (2, 8)] == [[], []]
    assert Account.objects.count() == before
    assert not AuditEvent.objects.filter(action="accounting.accounts_imported").exists()


def test_account_import_is_atomic_and_replay_safe(world):
    owner, _, company, *_, client = setup(world)
    path = prefix(company) + "accounts/import/"
    before = Account.objects.count()
    token = str(uuid4())
    rows = [
        {"code": "4000", "name": "Sales", "kind": "income"},
        {"code": "5000", "name": "Rent", "kind": "expense"},
        {"code": "2000", "name": "Payables", "kind": "liability"},
    ]
    bad = client.post(
        path,
        {
            "client_token": str(uuid4()),
            "rows": [*rows, {"code": "1000", "name": "Dup", "kind": "asset"}],
        },
        format="json",
    )
    assert bad.status_code == 400
    assert bad.json()["fields"]["rows"] == [
        "Row 4: This account code already exists in the company."
    ]
    assert Account.objects.count() == before

    response = client.post(path, {"client_token": token, "rows": rows}, format="json")
    assert response.status_code == 201, response.content
    assert response.json()["count"] == 3
    assert Account.objects.count() == before + 3
    assert Account.objects.get(company=company, code="4000").import_token is not None
    events = AuditEvent.objects.filter(action="accounting.accounts_imported")
    assert events.count() == 1 and events.get().metadata["count"] == 3

    replay = client.post(path, {"client_token": token, "rows": rows}, format="json")
    assert replay.status_code == 200
    assert [a["code"] for a in replay.json()["accounts"]] == ["2000", "4000", "5000"]
    assert Account.objects.count() == before + 3 and events.count() == 1

    changed = [*rows[:2], {"code": "2000", "name": "Payables ledger", "kind": "liability"}]
    conflict = client.post(path, {"client_token": token, "rows": changed}, format="json")
    assert conflict.status_code == 409
    fewer = client.post(path, {"client_token": token, "rows": rows[:2]}, format="json")
    assert fewer.status_code == 409
    assert Account.objects.count() == before + 3

    existing = client.post(path, {"client_token": str(uuid4()), "rows": rows[:1]}, format="json")
    assert existing.status_code == 400


def test_account_import_requires_the_account_grant(world):
    owner, preparer, company, *_ = setup(world)
    client = world[5].__class__()
    client.force_login(preparer)
    path = prefix(company) + "accounts/"
    assert client.get(path + "csv/").status_code == 403
    assert upload(client, path + "csv/", ACCOUNT_HEADER + "4000,Sales,income\n").status_code == 403
    body = {"client_token": str(uuid4()), "rows": account_rows("7000")}
    assert client.post(path + "import/", body, format="json").status_code == 403
    assert not Account.objects.filter(code="7000").exists()


def test_account_import_rejects_oversized_batches(world):
    owner, _, company, *_, client = setup(world)
    path = prefix(company) + "accounts/import/"
    rows = account_rows(*[f"A{n:04d}" for n in range(501)])
    response = client.post(path, {"client_token": str(uuid4()), "rows": rows}, format="json")
    assert response.status_code == 400
    assert not Account.objects.filter(code="A0000").exists()


def journal_text(*rows):
    return JOURNAL_HEADER + "".join(f"{row}\n" for row in rows)


def test_journal_preview_resolves_codes_and_reports_problems(world):
    owner, preparer, company, ledger, period, accounts, _ = setup(world)
    save_account(
        owner, company.pk, {"code": "OLD", "name": "Old", "kind": "asset", "is_active": False}
    )
    client = world[5].__class__()
    client.force_login(preparer)
    path = prefix(company) + "journals/csv/"
    assert client.get(path).content.decode().strip() == "account_code,debit,credit,memo"
    before = JournalEntry.objects.count()
    fields = {"entry_date": "2026-01-15", "description": "Import", "reference": "R1"}

    clean = upload(
        client, path, journal_text("1000,100.00,,Bank", "3000,,100.00,Capital"), **fields
    )
    data = clean.json()
    assert clean.status_code == 200 and data["valid"] is True and data["balanced"] is True
    assert data["debit_total"] == data["credit_total"] == "100.00"
    assert data["lines"][0]["account_name"] == "Bank" and data["currency"]

    unbalanced = upload(client, path, journal_text("1000,100,,", "3000,,60,"), **fields).json()
    assert unbalanced["valid"] is True and unbalanced["balanced"] is False
    assert unbalanced["debit_total"] == "100.00" and unbalanced["credit_total"] == "60.00"

    broken = upload(
        client,
        path,
        journal_text(
            "9999,10,,",
            "OLD,10,,",
            "1000,1.005,,",
            "1000,5,5,",
            "1000,,,",
            "3000,-1,,",
        ),
        **fields,
    ).json()
    assert broken["valid"] is False
    errors = {row["line"]: row["errors"] for row in broken["lines"]}
    assert "No account in this company has this code." in errors[2]
    assert "This account is archived." in errors[3]
    assert any("decimal places" in message for message in errors[4])
    assert errors[5] == ["Enter one positive debit or credit, with zero on the other side."]
    assert errors[6] == ["Enter one positive debit or credit, with zero on the other side."]
    assert any(issue["line"] == 7 for issue in broken["issues"])

    short = upload(client, path, journal_text("1000,5,,"), **fields).json()
    assert short["valid"] is False
    outside = upload(
        client,
        path,
        journal_text("1000,5,,", "3000,,5,"),
        entry_date="2030-01-01",
        description="Out of period",
    ).json()
    assert outside["valid"] is False and outside["header_errors"]
    assert JournalEntry.objects.count() == before


def test_journal_import_creates_one_replay_safe_draft(world):
    owner, preparer, company, ledger, period, accounts, _ = setup(world)
    client = world[5].__class__()
    client.force_login(preparer)
    path = prefix(company) + "journals/import/"
    token = str(uuid4())
    body = {
        "client_token": token,
        "entry_date": "2026-01-15",
        "description": "Imported capital",
        "reference": "IMP-1",
        "lines": [
            {"account_code": "1000", "debit": "100.00", "credit": "0", "memo": "Bank"},
            {"account_code": "3000", "debit": "0", "credit": "100.00", "memo": ""},
        ],
    }
    response = client.post(path, body, format="json")
    assert response.status_code == 201, response.content
    draft = response.json()
    assert draft["status"] == "draft" and len(draft["lines"]) == 2
    assert [line["account_code"] for line in draft["lines"]] == ["1000", "3000"]
    assert draft["lines"][0]["memo"] == "Bank"
    entry = JournalEntry.objects.get(pk=draft["id"])
    assert entry.client_token and str(entry.client_token) == token
    assert entry.preparer_ids == [str(preparer.pk)] and entry.number in ("", None)

    replay = client.post(path, body, format="json")
    assert replay.status_code == 200 and replay.json()["id"] == draft["id"]
    changed = {**body, "lines": [{**body["lines"][0], "debit": "90.00"}, body["lines"][1]]}
    assert client.post(path, changed, format="json").status_code == 409
    assert JournalEntry.objects.count() == 1

    # Archiving an account after the import must not break an exact replay.
    save_account(
        owner,
        company.pk,
        {"code": "3000", "name": "Capital", "kind": "equity", "is_active": False},
        accounts[1].pk,
        accounts[1].version,
    )
    assert client.post(path, body, format="json").status_code == 200

    # Independent posting: the importing preparer cannot post their own draft.
    post = prefix(company) + f"journals/{draft['id']}/post/"
    assert client.post(post, {"version": draft["version"]}, format="json").status_code == 403


def test_journal_import_rejects_bad_rows_and_size(world):
    owner, preparer, company, ledger, period, accounts, client = setup(world)
    path = prefix(company) + "journals/import/"
    header = {"entry_date": "2026-01-15", "description": "Bad"}
    lines = [
        {"account_code": "NOPE", "debit": "10", "credit": "0"},
        {"account_code": "3000", "debit": "0", "credit": "10"},
        {"account_code": "1000", "debit": "1", "credit": "1"},
    ]
    response = client.post(
        path, {"client_token": str(uuid4()), **header, "lines": lines}, format="json"
    )
    assert response.status_code == 400
    assert response.json()["fields"]["rows"] == [
        "Row 1: No account in this company has this code.",
        "Row 3: Enter one positive debit or credit, with zero on the other side.",
    ]
    many = [
        {"account_code": "1000" if n % 2 else "3000", "debit": "1", "credit": "0"}
        for n in range(101)
    ]
    big = client.post(path, {"client_token": str(uuid4()), **header, "lines": many}, format="json")
    assert big.status_code == 400
    one = client.post(
        path, {"client_token": str(uuid4()), **header, "lines": lines[:1]}, format="json"
    )
    assert one.status_code == 400
    assert not JournalEntry.objects.exists()


def test_imported_unbalanced_draft_cannot_post(world):
    owner, preparer, company, ledger, period, accounts, client = setup(world, independent=False)
    path = prefix(company) + "journals/import/"
    body = {
        "client_token": str(uuid4()),
        "entry_date": "2026-01-15",
        "description": "Unbalanced",
        "lines": [
            {"account_code": "1000", "debit": "100", "credit": "0"},
            {"account_code": "3000", "debit": "0", "credit": "60"},
        ],
    }
    response = client.post(path, body, format="json")
    assert response.status_code == 201
    row = JournalEntry.objects.get()
    with pytest.raises(ValidationError):
        post_journal(owner, company.pk, row.pk, row.version)


@pytest.mark.django_db(transaction=True)
def test_postgres_imports_run_as_the_restricted_runtime_role(world, runtime_role):
    owner, preparer, company, ledger, period, accounts, _ = setup(world)
    assert connection.vendor == "postgresql"
    with runtime_role():
        assert runtime_role_is_safe()
        with tenant_scope(owner, company.tenant_id):
            created, new = import_accounts(owner, company.pk, uuid4(), account_rows("7000", "7100"))
            assert new and len(created) == 2
            assert Account.objects.filter(company=company, code="7000").exists()
            lines = [
                {"account_code": "7000", "debit": "5", "credit": "0"},
                {"account_code": "3000", "debit": "0", "credit": "5"},
            ]
            header = {"entry_date": date(2026, 1, 15), "description": "Runtime import"}
            token = uuid4()
            row, made = import_journal(preparer, company.pk, token, header, lines)
            assert made and row.status == "draft" and row.lines.count() == 2
            again, made = import_journal(preparer, company.pk, token, header, lines)
            assert not made and again.pk == row.pk
