from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, transaction

from accounting.models import StockPosting
from accounting.services import save_account, set_period_state
from accounting.valuation import latest
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import tenant_scope
from masters.models import Partner
from masters.services import save_master
from purchasing.fulfillment import balance
from purchasing.inventory import post_document, reverse_document
from purchasing.models import StockDocument, StockDocumentLine
from purchasing.stock_corrections import bucket_movements, movement_snapshot, post_correction
from sales.reservations import reserve
from sales.services import confirm

from .test_fulfillment import ordered
from .test_receivables import prefix
from .test_valuation import configured, net

pytestmark = pytest.mark.django_db


def body(company, warehouse, item, counted, kind="count", **values):
    last, _ = movement_snapshot(bucket_movements(company.pk, warehouse.pk, item.pk))
    return {
        "kind": kind,
        "warehouse_id": str(warehouse.pk),
        "client_token": str(uuid4()),
        "reason": "Inventory verified",
        "lines": [
            {
                "item_id": str(item.pk),
                "expected_movement_id": str(last) if last else None,
                "counted_quantity": counted,
                **values,
            }
        ],
    }


def test_valued_opening_and_counts_reconcile_and_reverse_exactly(world):
    actor, company, item, warehouse, _, client, mappings, _ = configured(world)
    equity = save_account(
        actor,
        company.pk,
        {"code": "OPEN", "name": "Opening equity", "kind": "equity", "is_active": True},
    )
    edge = prefix(company)
    route = edge + "stock-corrections/"
    initial = body(company, warehouse, item, "3", "opening", entered_value="10")
    initial["offset_account_id"] = str(equity.pk)
    opts = client.get(route, {"warehouse_id": warehouse.pk, "item_id": item.pk})
    assert opts.json() == {
        "last_movement_id": None,
        "on_hand": "0.000000",
        "opening_allowed": True,
        "currency": "BDT",
        "decimal_places": 2,
    }
    opening = client.post(route, initial, format="json")
    assert opening.status_code == 201, opening.data
    assert client.post(route, initial, format="json").status_code == 200
    assert opening.json()["number"].startswith("OB-")
    assert opening.json()["entries"][0]["counted_quantity"] == "3.000000"
    assert "entered_value" not in opening.json()["entries"][0]
    opening_cost = StockPosting.objects.get(document_id=opening.json()["id"])
    assert net(opening_cost.journal, equity.pk) == -10

    down = client.post(route, body(company, warehouse, item, "2"), format="json")
    assert down.status_code == 201, down.data
    assert down.json()["entries"][0]["on_hand_before"] == "3.000000"
    down_cost = StockPosting.objects.get(document_id=down.json()["id"])
    assert net(down_cost.journal, mappings["issue_account_id"]) == Decimal("3.33")
    up = client.post(route, body(company, warehouse, item, "4"), format="json")
    assert up.status_code == 201, up.data
    up_cost = StockPosting.objects.get(document_id=up.json()["id"])
    assert net(up_cost.journal, mappings["issue_account_id"]) == Decimal("-6.67")
    assert latest(company.pk, warehouse.pk, item.pk).value_after == Decimal("13.34")
    assert balance(company.pk, warehouse.pk, item.pk) == 4

    def undo(response):
        return client.post(
            edge + f"stock-documents/{response.json()['id']}/reverse/",
            {"version": 1, "note": "Reverse test count"},
            format="json",
        )

    assert undo(opening).status_code == 409
    for row in (up, down, opening):
        result = undo(row)
        assert result.status_code == 200, result.data
    assert balance(company.pk, warehouse.pk, item.pk) == 0
    assert latest(company.pk, warehouse.pk, item.pk).value_after == 0
    replacement = body(company, warehouse, item, "1", "opening", entered_value="8")
    replacement["offset_account_id"] = str(equity.pk)
    assert client.post(route, replacement, format="json").status_code == 409


def test_count_rejects_an_intervening_movement_even_when_quantity_returns(world):
    actor, company, item, warehouse, _, client = ordered(world)
    route = prefix(company) + "stock-corrections/"
    result = client.post(route, body(company, warehouse, item, "3", "opening"), format="json")
    assert result.status_code == 201, result.data
    reverse_document(actor, company.pk, result.json()["id"], 1, "Correct opening posting")
    replaced = client.post(route, body(company, warehouse, item, "3", "opening"), format="json")
    assert replaced.status_code == 201, replaced.data
    stale = body(company, warehouse, item, "2")
    issue, _ = post_document(
        actor,
        company.pk,
        "issue",
        uuid4(),
        [{"item_id": item.pk, "quantity": "1"}],
        "Withdraw stock",
        source_warehouse_id=warehouse.pk,
    )
    reverse_document(actor, company.pk, issue.pk, issue.version, "Undo withdrawal")
    assert balance(company.pk, warehouse.pk, item.pk) == 3
    assert client.post(route, stale, format="json").status_code == 409
    assert (
        client.post(
            route, body(company, warehouse, item, "1", "opening"), format="json"
        ).status_code
        == 409
    )

    revision = current_revision(company)
    publish_revision(
        actor,
        company.pk,
        create_draft(
            actor,
            company.pk,
            {
                **revision.payload,
                "modules": [*revision.payload["modules"], "sales"],
            },
            revision.version,
        ).pk,
    )
    buyer = save_master(
        Partner, actor, company.pk, {"code": "BUY", "name": "Buyer", "is_customer": True}
    )
    sales_order, _ = confirm(
        actor,
        company.pk,
        buyer.pk,
        uuid4(),
        [
            {"item_id": item.pk, "quantity": "2", "unit_price": "4"},
        ],
    )
    reserve(
        actor, company.pk, sales_order.pk, sales_order.lines.get().pk, warehouse.pk, "2", uuid4()
    )
    assert client.post(route, body(company, warehouse, item, "1"), format="json").status_code == 409
    final = client.post(route, body(company, warehouse, item, "2"), format="json")
    assert final.status_code == 201, final.data
    assert StockPosting.objects.count() == 0


def test_positive_count_of_empty_valued_bucket_requires_cost_and_open_period(world):
    actor, company, item, warehouse, _, client, mappings, period = configured(world)
    route = prefix(company) + "stock-corrections/"
    assert client.post(route, body(company, warehouse, item, "2"), format="json").status_code == 400
    payload = body(company, warehouse, item, "2", entered_value="3")
    set_period_state(actor, company.pk, period.pk, period.version, True, "Closed test period")
    assert client.post(route, payload, format="json").status_code == 409
    assert not StockDocument.objects.exists()
    period.refresh_from_db()
    set_period_state(actor, company.pk, period.pk, period.version, False, "Reopen test period")
    posted = client.post(route, payload, format="json")
    assert posted.status_code == 201, posted.data
    cost = StockPosting.objects.get(document_id=posted.json()["id"])
    assert net(cost.journal, mappings["issue_account_id"]) == -3


@pytest.mark.django_db(transaction=True)
def test_postgres_correction_lines_and_commit_are_guarded(world, runtime_role):
    actor, company, item, warehouse, *_ = ordered(world)
    with runtime_role():
        with tenant_scope(actor, company.tenant_id):
            row, _ = post_correction(
                actor, company.pk, **body(company, warehouse, item, "3", "opening")
            )
            with pytest.raises(IntegrityError, match="lines are retained"), transaction.atomic():
                StockDocumentLine.objects.filter(document=row).update(quantity=4)
        with pytest.raises(IntegrityError, match="matching movements"), transaction.atomic():
            with tenant_scope(actor, company.tenant_id):
                StockDocument.objects.create(
                    company=company,
                    kind="count",
                    number="SC-EMPTY",
                    client_token=uuid4(),
                    reason="No stock lines",
                    created_by=actor,
                )
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS acct_stock_correction_commit IMMEDIATE")
