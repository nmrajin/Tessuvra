from datetime import timedelta

import pytest

from accounting.services import cancel_journal, reverse_journal, save_account
from foundation.models import CompanyRole

from .test_accounting import DAY, setup
from .test_financial_statements import account, journal

pytestmark = pytest.mark.django_db


def report(client, company, cash, rules=(), **overrides):
    path = (
        f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
        "financial-statements/cash-flow/"
    )
    return client.post(
        path,
        {
            "starts_on": DAY,
            "ends_on": DAY,
            "cash_account_ids": [str(row.pk) for row in cash],
            "classifications": [
                {"account_id": str(row.pk), "category": category} for row, category in rules
            ],
            **overrides,
        },
        format="json",
    )


@pytest.mark.parametrize("mode", ["saas", "standalone"])
def test_cash_flow_reconciles_and_classifies_posted_cash_movements(world, settings, mode):
    state = setup(world, independent=False)
    owner, reader, company, _, _, (bank, capital), client = state
    settings.ERP_DEPLOYMENT_MODE = mode
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    till = account(state, "1010", "Cash on hand", "asset")
    equipment = account(state, "1500", "Equipment", "asset")
    loan = account(state, "2000", "Loan", "liability")
    sales = account(state, "4000", "Revenue", "income")
    opening_day = DAY - timedelta(days=1)
    closing_day = DAY + timedelta(days=1)

    journal(state, opening_day, [(bank, "100.01", "0"), (capital, "0", "100.01")])
    journal(state, DAY, [(bank, "50.10", "0"), (sales, "0", "50.10")])
    journal(state, DAY, [(equipment, "15.00", "0"), (bank, "0", "15.00")])
    journal(state, DAY, [(bank, "40.00", "0"), (loan, "0", "40.00")])
    journal(state, DAY, [(till, "10.00", "0"), (bank, "0", "10.00")])
    journal(state, DAY, [(equipment, "18.00", "0"), (capital, "0", "18.00")])
    mixed = journal(
        state, DAY, [(bank, "20.00", "0"), (sales, "0", "12.00"), (capital, "0", "8.00")]
    )
    reversed_row = journal(state, DAY, [(bank, "17.00", "0"), (sales, "0", "17.00")])
    reverse_journal(owner, company.pk, reversed_row.pk, 2, DAY, "Duplicate receipt")
    journal(
        state,
        DAY,
        [(bank, "2.00", "0"), (sales, "0", "2.00"), (loan, "1.00", "0"), (loan, "0", "1.00")],
    )
    journal(state, closing_day, [(bank, "92", "0"), (sales, "0", "92")])
    journal(state, DAY, [(bank, "80", "0"), (sales, "0", "80")], post=False)
    cancelled = journal(state, DAY, [(bank, "90", "0"), (sales, "0", "90")], post=False)
    cancel_journal(owner, company.pk, cancelled.pk, 1, "Unneeded draft")
    save_account(
        owner,
        company.pk,
        {"code": till.code, "name": till.name, "kind": till.kind, "is_active": False},
        record_id=till.pk,
        expected_version=1,
    )

    CompanyRole.objects.filter(company=company).update(permissions=["finance.read"])
    client.force_login(reader)
    rules = [(sales, "operating"), (equipment, "investing"), (loan, "financing")]
    response = report(client, company, [bank, till], [*rules, (capital, "financing")])
    assert response.status_code == 200, response.data
    data = response.json()
    assert data["currency"] == "BDT" and data["decimal_places"] == 2
    assert data["opening"] == "100.0100" and data["closing"] == "197.1100"
    assert data["net_change"] == "97.1000" and data["difference"] == "0.0000"
    assert data["operating"] == {
        "receipts": "69.1000",
        "payments": "17.0000",
        "net": "52.1000",
        "journal_count": 4,
    }
    assert data["investing"]["net"] == "-15.0000"
    assert data["investing"]["payments"] == "15.0000"
    assert data["financing"]["net"] == "40.0000"
    assert data["unclassified"]["net"] == "20.0000"
    assert data["unclassified_journals"] == [
        {
            "id": str(mixed.pk),
            "number": mixed.number,
            "entry_date": str(DAY),
            "amount": "20.0000",
        }
    ]
    # An actor can apply a consistent classification to all of a journal's counterparts.
    result = report(client, company, [bank, till], [*rules, (capital, "operating")]).json()
    assert result["unclassified_journals"] == []
    assert result["operating"]["net"] == "72.1000"


def test_cash_flow_rejects_invalid_accounts_dates_and_unauthorized_reads(world):
    state = setup(world, independent=False)
    _, _, company, _, _, (bank, capital), client = state
    other, other_company = world[2], world[4]
    foreign = save_account(
        other,
        other_company.pk,
        {"code": "1000", "name": "Other bank", "kind": "asset", "is_active": True},
    )
    empty = report(client, company, [bank])
    assert empty.status_code == 200
    assert empty.json()["opening"] == empty.json()["closing"] == "0.0000"
    assert report(client, company, []).status_code == 400
    assert report(client, company, [capital]).status_code == 400
    assert report(client, company, [foreign]).status_code == 400
    assert report(client, company, [bank], [(foreign, "operating")]).status_code == 400
    assert report(client, company, [bank, bank]).status_code == 400
    assert report(client, company, [bank], [(bank, "operating")]).status_code == 400
    assert report(client, company, [bank], [(capital, "unsupported")]).status_code == 400
    assert report(client, company, [bank], ends_on=DAY - timedelta(days=1)).status_code == 400
    client.force_login(other)
    assert report(client, company, [bank]).status_code in (403, 404)


@pytest.mark.django_db(transaction=True)
def test_cash_flow_retains_exact_money_and_totals_beyond_review_limit(world, runtime_role):
    state = setup(world, independent=False, precision=4)
    _, _, company, _, _, (bank, capital), client = state
    largest = "99999999999999999999.0001"
    oldest = journal(state, DAY, [(bank, largest, "0"), (capital, "0", largest)])
    for _ in range(20):
        latest = journal(state, DAY, [(bank, "0.0001", "0"), (capital, "0", "0.0001")])
    with runtime_role():
        result = report(client, company, [bank])
    assert result.status_code == 200, result.data
    data = result.json()
    assert data["decimal_places"] == 4
    assert data["unclassified"]["journal_count"] == 21
    assert data["closing"] == data["net_change"] == "99999999999999999999.0021"
    assert data["closing"] == data["unclassified"]["receipts"]
    assert data["difference"] == "0.0000"
    assert len(data["unclassified_journals"]) == 20
    assert data["unclassified_journals"][0]["id"] == str(latest.pk)
    assert str(oldest.pk) not in [row["id"] for row in data["unclassified_journals"]]
