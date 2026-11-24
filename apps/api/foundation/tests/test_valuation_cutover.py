from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, transaction

from accounting.models import StockPosting, StockValuationSetup
from accounting.services import LedgerConflict, post_journal, save_account, save_journal, save_setup
from accounting.valuation import activate_setup, company_day, latest
from foundation.tenancy import tenant_scope
from purchasing.fulfillment import balance, reverse_receipt
from purchasing.models import StockMovement

from .test_receivables import prefix
from .test_valuation import configured, issue, net, receive

pytestmark = pytest.mark.django_db


def equity_account(actor, company):
    return save_account(
        actor,
        company.pk,
        {"code": "CUTOVER", "name": "Cutover equity", "kind": "equity", "is_active": True},
    )


def request_body(preview, accounts, equity, total_value="31.25"):
    return {
        "accounts": {key: str(value) for key, value in accounts.items()},
        "offset_id": str(equity.pk),
        "last_movement_id": preview["last_movement_id"],
        "reference": "Verified opening costs",
        "buckets": [
            {
                "warehouse_id": row["warehouse_id"],
                "item_id": row["item_id"],
                "total_value": total_value,
            }
            for row in preview["buckets"]
        ],
    }


def test_cutover_prices_existing_stock_and_reconciles_only_ledger_delta(world):
    state = configured(world, activate_now=False)
    actor, company, item, warehouse, _, client, accounts, _ = state
    receipt = receive(state, "2")
    equity = equity_account(actor, company)
    day = company_day(company)
    save_setup(actor, company.pk, 1, 2, False)
    existing_gl, _ = save_journal(
        actor,
        company.pk,
        {
            "entry_date": str(day),
            "description": "Prior inventory balance",
            "reference": "OLD-GL",
            "lines": [
                {
                    "account_id": str(accounts["inventory_account_id"]),
                    "debit": "20",
                    "credit": "0",
                    "memo": "",
                },
                {"account_id": str(equity.pk), "debit": "0", "credit": "20", "memo": ""},
            ],
        },
        client_token=uuid4(),
    )
    post_journal(actor, company.pk, existing_gl.pk, existing_gl.version)
    root = prefix(company)
    route = root + "stock-valuation/cutover/"
    preview = client.get(route)
    assert preview.status_code == 200, preview.data
    data = preview.json()
    assert data["buckets"] == [
        {
            "warehouse_id": str(warehouse.pk),
            "item_id": str(item.pk),
            "warehouse_code": warehouse.code,
            "item_code": item.code,
            "unit_code": item.base_unit.code,
            "quantity": "2.000000",
        }
    ]
    payload = request_body(data, accounts, equity)
    response = client.post(route, payload, format="json")
    assert response.status_code == 201, response.data
    assert response.json()["cutover_date"] == day.isoformat()
    assert client.post(route, payload, format="json").status_code == 200
    assert client.post(route, {**payload, "reference": "Changed"}, format="json").status_code == 409
    cutover = StockPosting.objects.get(is_cutover=True)
    assert cutover.journal_id
    assert net(cutover.journal, accounts["inventory_account_id"]) == Decimal("11.25")
    assert cutover.entries.get().movement_id is None
    assert StockMovement.objects.count() == 1
    assert balance(company.pk, warehouse.pk, item.pk) == 2
    detail = client.get(root + f"stock-postings/{cutover.pk}/").json()
    assert detail["kind"] == "valuation_cutover" and detail["entries"][0]["quantity"] is None
    assert client.get(root + "stock-values/", {"as_of": day - timedelta(days=1)}).status_code == 409
    result = client.get(root + "stock-values/", {"as_of": day}).json()
    assert result["total_value"] == result["ledger_value"] == "31.2500"
    assert result["results"][0]["unit_code"] == item.base_unit.code

    with pytest.raises(LedgerConflict, match="predates"):
        reverse_receipt(
            actor, company.pk, receipt.pk, receipt.version, receipt.order.version, "Old"
        )
    issue(state, "1")
    assert latest(company.pk, warehouse.pk, item.pk).value_after == Decimal("15.62")


def test_cutover_rechecks_snapshot_and_requires_every_bucket(world):
    state = configured(world, activate_now=False)
    actor, company, _, _, _, client, accounts, _ = state
    receive(state)
    equity = equity_account(actor, company)
    route = prefix(company) + "stock-valuation/cutover/"
    original = request_body(client.get(route).json(), accounts, equity)
    assert client.post(route, {**original, "buckets": []}, format="json").status_code == 400
    receive(state)
    assert client.post(route, original, format="json").status_code == 409
    assert not StockValuationSetup.objects.exists()
    assert not StockPosting.objects.exists()


def test_zero_balance_history_can_cut_over_without_a_journal(world):
    state = configured(world, activate_now=False)
    actor, company, _, _, _, client, accounts, _ = state
    receipt = receive(state)
    reverse_receipt(actor, company.pk, receipt.pk, receipt.version, receipt.order.version, "Undo")
    equity = equity_account(actor, company)
    route = prefix(company) + "stock-valuation/cutover/"
    preview = client.get(route).json()
    assert preview["buckets"] == []
    response = client.post(route, request_body(preview, accounts, equity), format="json")
    assert response.status_code == 201, response.data
    row = StockPosting.objects.get(is_cutover=True)
    assert row.journal_id is None and row.entries.count() == 0
    receipt = receive(state)
    assert StockPosting.objects.filter(receipt=receipt, finalized=True).exists()


@pytest.mark.django_db(transaction=True)
def test_postgres_cannot_commit_historical_setup_without_cutover(world, runtime_role):
    state = configured(world, activate_now=False)
    actor, company, _, _, _, _, accounts, _ = state
    receive(state)
    with runtime_role():
        with pytest.raises(IntegrityError, match="finalized cutover"), transaction.atomic():
            with tenant_scope(actor, company.tenant_id):
                activate_setup(actor, company.pk, accounts, historical=True)
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS acct_cutover_commit IMMEDIATE")
