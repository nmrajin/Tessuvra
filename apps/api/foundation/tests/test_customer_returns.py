from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.utils import timezone

from accounting.models import ReceivableEntry, StockPosting
from accounting.receivables import ACCOUNT_KINDS, configure, post, post_return
from accounting.services import save_account
from accounting.valuation import company_day, latest
from foundation.tenancy import tenant_scope
from purchasing.fulfillment import balance
from purchasing.inventory import post_document
from purchasing.models import StockDocument, StockDocumentLine
from purchasing.services import RequisitionConflict
from sales.services import fulfill

from .test_receivables import prefix
from .test_sales_fulfillment import sales_state
from .test_valuation import net

pytestmark = pytest.mark.django_db


def invoiced(world):
    actor, company, item, warehouse, order, client, stock_accounts = sales_state(
        world, unit_price="12.3456"
    )
    fulfillment, _ = fulfill(
        actor,
        company.pk,
        order.pk,
        order.version,
        uuid4(),
        [{"order_line_id": str(order.lines.get(item=item).pk), "quantity": "2"}],
        warehouse_id=warehouse.pk,
    )
    mappings = {
        f"{field}_id": save_account(
            actor, company.pk, {"code": field, "name": field, "kind": kind, "is_active": True}
        ).pk
        for field, kind in ACCOUNT_KINDS.items()
    }
    configure(actor, company.pk, mappings)
    invoice, _ = post(
        actor, company.pk, "invoice", fulfillment.pk, uuid4(), due_date=company_day(company)
    )
    dispatch_line = fulfillment.stock_document.entries.get()
    return actor, company, item, warehouse, invoice, dispatch_line, client, stock_accounts, mappings


def payload(line, quantity="1"):
    return {
        "client_token": str(uuid4()),
        "note": "Saleable stock returned by customer",
        "lines": [{"dispatch_line_id": str(line.pk), "quantity": quantity}],
    }


def test_paid_invoice_returns_restore_cost_and_create_exact_customer_credit(world):
    actor, company, item, warehouse, invoice, line, client, stock_accounts, mappings = invoiced(
        world
    )
    assert invoice.amount == Decimal("24.69")
    post(
        actor, company.pk, "collection", invoice.pk, uuid4(), reference="BANK-FULL", amount="24.69"
    )
    base = prefix(company) + "receivables/"
    endpoint = base + f"{invoice.pk}/returns/"
    options = client.get(endpoint).json()
    assert options["warehouse"] == warehouse.code
    assert options["lines"][0]["returnable"] == "2.000000"
    first_command = payload(line)
    first = client.post(endpoint, first_command, format="json")
    assert first.status_code == 201, first.data
    assert client.post(endpoint, first_command, format="json").status_code == 200
    second = client.post(endpoint, payload(line), format="json")
    assert second.status_code == 201, second.data
    assert first.json()["amount"] == "12.3500" and second.json()["amount"] == "12.3400"
    assert client.post(endpoint, payload(line), format="json").status_code == 409
    assert balance(company.pk, warehouse.pk, item.pk) == 2
    assert latest(company.pk, warehouse.pk, item.pk).value_after == Decimal("24.69")

    credit = ReceivableEntry.objects.get(pk=first.json()["id"])
    assert net(credit.journal, mappings["revenue_account_id"]) == Decimal("12.35")
    cost = StockPosting.objects.get(document=credit.stock_return)
    assert net(cost.journal, stock_accounts["issue_account_id"]) == Decimal("-12.35")
    totals = client.get(base + "summary/").json()
    assert totals["total"] == totals["ledger_total"] == "-24.6900"
    assert totals["customer_credits"] == "24.6900" and totals["overdue"] == "0.0000"

    credit_detail = client.get(base + f"{credit.pk}/").json()
    assert credit_detail["returned_lines"][0]["item"] == item.code
    inventory_reverse = prefix(company) + f"stock-documents/{credit.stock_return_id}/reverse/"
    assert (
        client.post(
            inventory_reverse, {"version": 1, "note": "Wrong return"}, format="json"
        ).status_code
        == 409
    )
    first_reverse = base + f"{credit.pk}/reverse/"
    second_reverse = base + f"{second.json()['id']}/reverse/"
    correction = {"client_token": str(uuid4()), "note": "Wrong return"}
    assert client.post(first_reverse, correction, format="json").status_code == 409
    assert client.post(second_reverse, correction, format="json").status_code == 201
    correction["client_token"] = str(uuid4())
    assert client.post(first_reverse, correction, format="json").status_code == 201
    assert client.post(first_reverse, correction, format="json").status_code == 200
    assert balance(company.pk, warehouse.pk, item.pk) == 0
    assert client.get(base + "summary/").json()["total"] == "0.0000"


def test_return_correction_rolls_back_credit_reversal_if_stock_was_consumed(world):
    actor, company, item, warehouse, invoice, line, client, *_ = invoiced(world)
    credit, _ = post_return(actor, company.pk, invoice.pk, **payload(line))
    post_document(
        actor,
        company.pk,
        "issue",
        uuid4(),
        [{"item_id": str(item.pk), "quantity": "1"}],
        "Consumed returned stock",
        source_warehouse_id=warehouse.pk,
    )
    response = client.post(
        prefix(company) + f"receivables/{credit.pk}/reverse/",
        {"client_token": str(uuid4()), "note": "Undo return"},
        format="json",
    )
    assert response.status_code == 409
    assert not ReceivableEntry.objects.filter(reverses=credit).exists()
    credit.stock_return.refresh_from_db()
    assert credit.stock_return.reversed_at is None


@pytest.mark.django_db(transaction=True)
def test_postgres_customer_return_sources_and_credit_correction_are_guarded(world, runtime_role):
    actor, company, _, _, invoice, line, _, *_ = invoiced(world)
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        credit, _ = post_return(actor, company.pk, invoice.pk, **payload(line))
        with (
            pytest.raises(IntegrityError, match="return stock lines are retained"),
            transaction.atomic(),
        ):
            StockDocumentLine.objects.filter(document=credit.stock_return).update(quantity=2)
        with pytest.raises(IntegrityError, match="linked customer credit"), transaction.atomic():
            StockDocument.objects.filter(pk=credit.stock_return_id).update(
                reversed_at=timezone.now(), reversed_by=actor, version=2
            )


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_returns_cannot_exceed_dispatch(world):
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent customer returns require PostgreSQL.")
    actor, company, _, _, invoice, line, _, *_ = invoiced(world)
    barrier = Barrier(2)

    def attempt(_):
        try:
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                post_return(actor, company.pk, invoice.pk, **payload(line, "2"))
            return True
        except RequisitionConflict:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == [False, True]
    assert ReceivableEntry.objects.filter(kind="credit").count() == 1
