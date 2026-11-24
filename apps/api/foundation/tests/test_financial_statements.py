import uuid
from datetime import timedelta

import pytest

from accounting.services import (
    cancel_journal,
    post_journal,
    reverse_journal,
    save_account,
    save_journal,
)

from .test_accounting import DAY, setup

pytestmark = pytest.mark.django_db


def account(state, code, name, kind):
    owner, _, company, *_ = state
    return save_account(
        owner, company.pk, {"code": code, "name": name, "kind": kind, "is_active": True}
    )


def journal(state, when, lines, post=True):
    owner, _, company, *_ = state
    row, _ = save_journal(
        owner,
        company.pk,
        {
            "entry_date": when,
            "reference": "TEST-STMT",
            "description": "Statement journal",
            "lines": [
                {"account_id": str(acct.pk), "debit": debit, "credit": credit, "memo": ""}
                for acct, debit, credit in lines
            ],
        },
        client_token=uuid.uuid4(),
    )
    if post:
        return post_journal(owner, company.pk, row.pk, 1)[0]
    return row


def statement_path(company, start=DAY, end=DAY):
    return (
        f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
        f"financial-statements/?starts_on={start}&ends_on={end}"
    )


@pytest.mark.parametrize("mode", ["saas", "standalone"])
def test_financial_statements_include_only_posted_balances_at_correct_dates(world, settings, mode):
    state = setup(world, independent=False)
    owner, _, company, _, _, (bank, capital), client = state
    settings.ERP_DEPLOYMENT_MODE = mode
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    revenue = account(state, "4000", "Product revenue", "income")
    costs = account(state, "5000", "Operating expenses", "expense")
    loan = account(state, "2000", "Bank loan", "liability")
    prior = DAY - timedelta(days=1)
    journal(state, prior, [(bank, "100", "0"), (capital, "0", "100")])
    journal(state, prior, [(bank, "200", "0"), (loan, "0", "200")])
    journal(state, prior, [(bank, "70", "0"), (revenue, "0", "70")])
    journal(state, DAY, [(bank, "40", "0"), (revenue, "0", "40")])
    journal(state, DAY, [(costs, "15", "0"), (bank, "0", "15")])
    correction = journal(state, DAY, [(bank, "10", "0"), (revenue, "0", "10")])
    reverse_journal(owner, company.pk, correction.pk, 2, DAY, "Duplicate transaction")
    journal(state, DAY + timedelta(days=1), [(bank, "50", "0"), (revenue, "0", "50")])
    journal(state, DAY, [(bank, "99", "0"), (revenue, "0", "99")], post=False)
    cancelled = journal(state, DAY, [(bank, "88", "0"), (revenue, "0", "88")], post=False)
    cancel_journal(owner, company.pk, cancelled.pk, 1, "Rejected draft")
    save_account(
        owner,
        company.pk,
        {
            "code": revenue.code,
            "name": revenue.name,
            "kind": revenue.kind,
            "is_active": False,
        },
        record_id=revenue.pk,
        expected_version=1,
    )

    result = client.get(statement_path(company))
    assert result.status_code == 200, result.data
    data = result.data
    income = data["income_statement"]
    assert income["income"]["total"] == "40.0000"
    assert income["income"]["accounts"][0]["is_active"] is False
    assert income["expenses"]["total"] == "15.0000"
    assert income["net_income"] == "25.0000"
    balance = data["balance_sheet"]
    assert balance["assets"]["total"] == "395.0000"
    assert balance["liabilities"]["total"] == "200.0000"
    assert balance["equity"]["total"] == "100.0000"
    assert balance["unclosed_earnings"] == "95.0000"
    assert balance["total_equity"] == "195.0000"
    assert balance["total_liabilities_and_equity"] == "395.0000"
    assert balance["difference"] == "0.0000"
    assert data["currency"] == "BDT" and data["decimal_places"] == 2


def test_financial_statements_handle_losses_and_transfers_to_equity(world):
    state = setup(world, independent=False)
    _, _, company, _, _, (bank, capital), client = state
    revenue = account(state, "4000", "Revenue", "income")
    costs = account(state, "5000", "Expenses", "expense")
    journal(state, DAY, [(bank, "30", "0"), (revenue, "0", "30")])
    journal(state, DAY, [(costs, "70", "0"), (bank, "0", "70")])
    data = client.get(statement_path(company)).data
    assert data["income_statement"]["net_income"] == "-40.0000"
    assert data["balance_sheet"]["assets"]["total"] == "-40.0000"
    assert data["balance_sheet"]["unclosed_earnings"] == "-40.0000"
    day_after = DAY + timedelta(days=1)
    journal(
        state,
        day_after,
        [
            (revenue, "30", "0"),
            (capital, "40", "0"),
            (costs, "0", "70"),
        ],
    )
    data = client.get(statement_path(company, DAY, day_after)).data
    sheet = data["balance_sheet"]
    assert sheet["unclosed_earnings"] == "0.0000"
    assert sheet["total_equity"] == "-40.0000" and sheet["difference"] == "0.0000"
    assert client.get(statement_path(company, day_after, DAY)).status_code == 400


def test_financial_statements_keep_ledger_precision_and_company_scope(world):
    state = setup(world, independent=False, precision=4)
    _, _, company, _, _, (bank, _), client = state
    sales = account(state, "4000", "Revenue", "income")
    amount = "99999999999999999999.0001"
    journal(state, DAY, [(bank, amount, "0"), (sales, "0", amount)])
    data = client.get(statement_path(company)).data
    assert data["decimal_places"] == 4
    assert data["income_statement"]["net_income"] == amount
    assert data["balance_sheet"]["unclosed_earnings"] == amount
    assert data["balance_sheet"]["difference"] == "0.0000"
    client.force_login(world[2])
    assert client.get(statement_path(company)).status_code in (403, 404)
