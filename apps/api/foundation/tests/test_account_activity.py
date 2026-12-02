"""General-ledger account activity: posted lines per account that close on the trial balance."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection

from accounting.models import Account
from accounting.services import (
    cancel_journal,
    post_journal,
    reverse_journal,
    save_account,
    save_journal,
)
from accounting.valuation import company_day
from foundation.models import AuditEvent, CompanyRole, Membership
from foundation.tenancy import tenant_scope

from .test_payables import command, supplier_setup
from .test_receivables import prefix
from .test_report_exports import INJECTION, assert_export_grants, disable_modules, parse
from .test_valuation import receive

pytestmark = pytest.mark.django_db
ZERO = "0.0000"


def activity(client, company, account, day_from, day_to, suffix=""):
    url = prefix(company) + f"accounts/{account.pk}/activity/{suffix}"
    return client.get(url, {"from": day_from, "to": day_to})


def trial_net(client, company, account, day):
    report = client.get(prefix(company) + "trial-balance/", {"as_of": day}).json()
    row = next(item for item in report["results"] if item["id"] == str(account.pk))
    return str(Decimal(row["balance_debit"]) - Decimal(row["balance_credit"]))


def money(value):
    return f"{Decimal(value):.4f}"


def manual(state, world, day, debit, credit, amount, reference, memo="Manual"):
    """Prepare with the member and post with the owner (independent posting)."""
    owner, company, *_ = state
    values = {
        "entry_date": day,
        "description": f"Journal {reference}",
        "reference": reference,
        "lines": [
            {"account_id": str(debit.pk), "debit": amount, "credit": "0", "memo": memo},
            {"account_id": str(credit.pk), "debit": "0", "credit": amount, "memo": "Offset"},
        ],
    }
    row, _ = save_journal(world[1], company.pk, values, client_token=uuid.uuid4())
    return row


def preparer_role(state, world):
    owner, company, *_ = state
    role = CompanyRole.objects.create(
        company=company,
        name="Preparer",
        permissions=["finance.read", "finance.draft", "finance.post", "finance.reverse"],
    )
    Membership.objects.filter(company=company, user=world[1]).update(custom_role=role)


def build(world):
    state, _ = supplier_setup(world)
    preparer_role(state, world)
    owner, company, *_, client, values, _ = state
    day = company_day(company)
    inventory = Account.objects.get(pk=values["inventory_account_id"])
    capital = save_account(
        owner,
        company.pk,
        {"code": "3100", "name": "Capital", "kind": "equity", "is_active": True},
    )
    return state, company, owner, client, day, inventory, capital


def test_activity_lists_manual_system_and_reversal_lines_and_closes_on_the_trial_balance(world):
    state, company, owner, client, day, inventory, capital = build(world)
    opening = post_journal(
        owner,
        company.pk,
        manual(state, world, day - timedelta(days=5), inventory, capital, "50", "OPEN-1").pk,
        1,
    )
    receive(state, "2")
    first = manual(state, world, day - timedelta(days=1), inventory, capital, "12.5", "M-1")
    first = post_journal(owner, company.pk, first.pk, 1)[0]
    second = manual(state, world, day, capital, inventory, "4", "M-2", memo="Withdrawal")
    post_journal(owner, company.pk, second.pk, 1)
    reversal, _ = reverse_journal(owner, company.pk, first.pk, 2, day + timedelta(days=1), "Oops")
    assert opening[0].status == "posted"

    full = activity(client, company, inventory, day - timedelta(days=10), day + timedelta(days=3))
    assert full.status_code == 200, full.content
    report = full.json()
    assert report["account"] == {
        "id": str(inventory.pk),
        "code": inventory.code,
        "name": inventory.name,
        "kind": "asset",
        "is_active": True,
    }
    assert report["normal_balance"] == "debit"
    assert report["currency"] and report["decimal_places"] == 2
    assert report["opening_balance"] == ZERO
    lines = report["lines"]
    assert [line["origin"] for line in lines] == [
        "manual",
        "manual",
        "stock",
        "manual",
        "manual",
    ]
    dates = [line["entry_date"] for line in lines]
    assert dates == sorted(dates) and dates[0] == str(day - timedelta(days=5))
    by_ref = {line["reference"]: line for line in lines}
    assert by_ref["M-1"]["debit"] == "12.5000" and by_ref["M-1"]["credit"] == ZERO
    assert by_ref["M-1"]["memo"] == "Manual" and by_ref["M-1"]["description"] == "Journal M-1"
    assert by_ref["M-1"]["number"] == first.number
    assert by_ref["M-1"]["reversal_id"] == str(reversal.pk) and by_ref["M-1"]["reverses_id"] is None
    assert by_ref["M-2"]["credit"] == "4.0000" and by_ref["M-2"]["memo"] == "Offset"
    mirrored = by_ref[f"Reversal {first.number}"]
    assert mirrored["journal_id"] == str(reversal.pk)
    assert mirrored["credit"] == "12.5000" and mirrored["reverses_id"] == str(first.pk)
    system = next(line for line in lines if line["origin"] == "stock")
    assert Decimal(system["debit"]) > 0
    # Running balances accumulate in order and the totals add up to the closing balance.
    running = Decimal(0)
    for line in lines:
        running += Decimal(line["debit"]) - Decimal(line["credit"])
        assert line["balance"] == money(running)
    assert report["closing_balance"] == money(running)
    assert report["total_debits"] == money(sum(Decimal(line["debit"]) for line in lines))
    assert report["total_credits"] == money(sum(Decimal(line["credit"]) for line in lines))
    assert Decimal(report["closing_balance"]) == (
        Decimal(report["opening_balance"])
        + Decimal(report["total_debits"])
        - Decimal(report["total_credits"])
    )

    # The closing balance agrees with the trial balance net on every date.
    for offset in range(-8, 4):
        to = day + timedelta(days=offset)
        ranged = activity(client, company, inventory, day - timedelta(days=20), to).json()
        assert ranged["closing_balance"] == money(trial_net(client, company, inventory, to)), offset
        assert ranged["opening_balance"] == ZERO
    # A later start moves earlier postings into the opening balance without changing the close.
    later = activity(client, company, inventory, day, day + timedelta(days=3)).json()
    assert later["opening_balance"] == money(
        trial_net(client, company, inventory, day - timedelta(days=1))
    )
    assert later["closing_balance"] == report["closing_balance"]
    assert later["lines"][0]["balance"] == money(
        Decimal(later["opening_balance"])
        + Decimal(later["lines"][0]["debit"])
        - Decimal(later["lines"][0]["credit"])
    )
    quiet = activity(client, company, inventory, day + timedelta(days=2), day + timedelta(days=3))
    assert quiet.json()["lines"] == []
    assert quiet.json()["opening_balance"] == quiet.json()["closing_balance"]
    # Credit-normal accounts report the same signed convention with the opposite normal side.
    other = activity(client, company, capital, day - timedelta(days=10), day).json()
    assert other["normal_balance"] == "credit"
    assert other["closing_balance"] == money(trial_net(client, company, capital, day))
    assert Decimal(other["closing_balance"]) < 0


def test_drafts_and_cancelled_journals_are_excluded(world):
    state, company, owner, client, day, inventory, capital = build(world)
    posted = manual(state, world, day, inventory, capital, "10", "KEEP")
    post_journal(owner, company.pk, posted.pk, 1)
    manual(state, world, day, inventory, capital, "99", "DRAFT")
    gone = manual(state, world, day, inventory, capital, "77", "GONE")
    cancel_journal(owner, company.pk, gone.pk, 1, "Mistake")
    report = activity(client, company, inventory, day, day).json()
    assert [line["reference"] for line in report["lines"]] == ["KEEP"]
    assert report["closing_balance"] == "10.0000"
    assert report["closing_balance"] == money(trial_net(client, company, inventory, day))


def test_archived_account_is_still_reportable(world):
    state, company, owner, client, day, inventory, capital = build(world)
    row = post_journal(
        owner, company.pk, manual(state, world, day, inventory, capital, "8", "OLD").pk, 1
    )
    assert row[0].status == "posted"
    save_account(
        owner,
        company.pk,
        {"code": capital.code, "name": capital.name, "kind": "equity", "is_active": False},
        record_id=capital.pk,
        expected_version=capital.version,
    )
    report = activity(client, company, capital, day, day).json()
    assert report["account"]["is_active"] is False
    assert report["closing_balance"] == "-8.0000" and len(report["lines"]) == 1
    # History stays readable when the module is later disabled.
    disable_modules(owner, company)
    assert activity(client, company, capital, day, day).status_code == 200
    assert activity(client, company, capital, day, day, "export/").status_code == 200


def test_activity_validation_scope_grants_and_line_limit(world, monkeypatch):
    state, company, owner, client, day, inventory, capital = build(world)
    post_journal(owner, company.pk, manual(state, world, day, inventory, capital, "5", "ONE").pk, 1)
    root = prefix(company) + f"accounts/{inventory.pk}/activity/"
    good = {"from": day, "to": day}
    assert client.get(root, good).status_code == 200
    assert client.get(root, {"from": day, "to": day - timedelta(days=1)}).status_code == 400
    assert client.get(root, {"to": day}).status_code == 400
    assert client.get(root, {"from": day}).status_code == 400
    assert client.get(root, {**good, "from": "bad"}).status_code == 400
    assert client.get(root, {**good, "extra": "1"}).status_code == 400
    assert client.post(root, good).status_code == 405
    missing = prefix(company) + f"accounts/{uuid.uuid4()}/activity/"
    assert client.get(missing, good).status_code == 404
    foreign = save_account(
        world[2],
        world[4].pk,
        {"code": "B100", "name": "Beta", "kind": "asset", "is_active": True},
    )
    assert client.get(prefix(company) + f"accounts/{foreign.pk}/activity/", good).status_code == 404
    assert (
        client.get(root + "export/", {**good, "from": day + timedelta(days=1)}).status_code == 400
    )
    client.force_login(world[2])
    assert client.get(root, good).status_code == 404
    client.force_login(world[1])
    Membership.objects.filter(company=company, user=world[1]).update(custom_role=None)
    assert client.get(root, good).status_code == 403
    client.force_login(owner)
    monkeypatch.setattr("accounting.account_activity.MAX_ACTIVITY_LINES", 1)
    limited = client.get(root, {"from": day - timedelta(days=30), "to": day})
    assert limited.status_code == 200
    monkeypatch.setattr("accounting.account_activity.MAX_ACTIVITY_LINES", 0)
    limited = client.get(root, good)
    assert limited.status_code == 400 and "Narrow the dates" in str(limited.json())
    assert client.get(root + "export/", good).status_code == 400


def test_activity_csv_matches_json_escapes_formulas_and_records_activity(world):
    state, company, owner, client, day, inventory, capital = build(world)
    inventory = save_account(
        owner,
        company.pk,
        {"code": "1099.X", "name": INJECTION, "kind": "asset", "is_active": True},
    )
    post_journal(
        owner,
        company.pk,
        manual(state, world, day - timedelta(days=2), inventory, capital, "3", "PRE").pk,
        1,
    )
    row = manual(state, world, day, inventory, capital, "7.25", "=CMD()", memo="@memo")
    post_journal(owner, company.pk, row.pk, 1)
    params = {"from": day - timedelta(days=1), "to": day}
    report = activity(client, company, inventory, params["from"], day).json()
    response = activity(client, company, inventory, params["from"], day, "export/")
    assert response["Content-Disposition"] == (
        f'attachment; filename="tessuvra-account-1099.X-{day}.csv"'
    )
    opening, line, closing = parse(response)
    assert report["opening_balance"] == "3.0000"
    assert opening["Journal"] == "Opening balance" and opening["Date"] == str(params["from"])
    assert opening["Balance"] == "3.0000" and opening["Debit"] == ""
    assert opening["Account code"] == "1099.X" and opening["Account name"] == "'" + INJECTION
    assert opening["Currency"] == report["currency"]
    assert line["Journal"] == report["lines"][0]["number"] and line["Origin"] == "manual"
    assert line["Reference"] == "'=CMD()" and line["Memo"] == "'@memo"
    assert line["Debit"] == "7.2500" and line["Credit"] == ZERO and line["Balance"] == "10.2500"
    assert closing["Journal"] == "Closing balance" and closing["Date"] == str(day)
    assert closing["Debit"] == report["total_debits"] == "7.2500"
    assert closing["Credit"] == report["total_credits"]
    assert closing["Balance"] == report["closing_balance"] == "10.2500"
    event = AuditEvent.objects.get(company=company, action="accounting.report_exported")
    assert event.metadata == {
        "report": "account_activity",
        "account_id": str(inventory.pk),
        "date_from": str(params["from"]),
        "date_to": str(day),
        "rows": 1,
    }


def test_activity_export_needs_the_export_grant(world):
    state, company, owner, client, day, inventory, capital = build(world)
    post_journal(owner, company.pk, manual(state, world, day, inventory, capital, "5", "ONE").pk, 1)
    path = prefix(company) + f"accounts/{inventory.pk}/activity/export/"
    cases = [(path, {"from": day, "to": day}, ["finance.read"], "finance.export")]
    assert_export_grants(world, owner, company, client, cases)


@pytest.mark.django_db(transaction=True)
def test_postgres_runtime_role_reads_account_activity_and_export(world, runtime_role):
    if connection.vendor != "postgresql":
        pytest.skip("Restricted runtime role needs PostgreSQL.")
    state, _ = supplier_setup(world)
    owner, company, *_, client, values, _ = state
    day = company_day(company)
    inventory = Account.objects.get(pk=values["inventory_account_id"])
    command(state, "bill", receive(state, "2"), "20", "RLS-BILL")
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        report = activity(client, company, inventory, day, day)
        assert report.status_code == 200, report.content
        assert report.json()["lines"] and report.json()["closing_balance"] != ZERO
        exported = activity(client, company, inventory, day, day, "export/")
        assert exported.status_code == 200 and exported.has_header("Content-Disposition")
