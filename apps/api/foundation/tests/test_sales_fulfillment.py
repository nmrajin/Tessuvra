from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.utils import timezone

from accounting.models import StockPosting
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import _database_scope, tenant_scope
from masters.models import Item, Partner
from masters.services import save_master
from purchasing.fulfillment import balance
from sales.models import SalesFulfillment, SalesFulfillmentLine
from sales.services import SalesConflict, confirm, fulfill, reverse_fulfillment

from .test_sales import url
from .test_valuation import configured, net, receive

pytestmark = pytest.mark.django_db


def sales_state(world, *, stock=True, unit_price="20"):
    state = configured(world)
    actor, company, item, warehouse, _, client, accounts, _ = state
    receive(state, "2")
    revision = current_revision(company)
    payload = {**revision.payload, "modules": [*revision.payload["modules"], "sales"]}
    publish_revision(
        actor, company.pk, create_draft(actor, company.pk, payload, revision.version).pk
    )
    customer = save_master(
        Partner, actor, company.pk, {"code": "CUST", "name": "Customer", "is_customer": True}
    )
    service = save_master(
        Item,
        actor,
        company.pk,
        {
            "code": "LABOR",
            "name": "Installation",
            "kind": "service",
            "base_unit_id": item.base_unit_id,
        },
    )
    order, _ = confirm(
        actor,
        company.pk,
        customer.pk,
        uuid4(),
        [
            {"item_id": selected.pk, "quantity": "3", "unit_price": unit_price}
            for selected in ([item, service] if stock else [service])
        ],
    )
    return actor, company, item, warehouse, order, client, accounts


def request_values(order, warehouse=None, quantity="1"):
    return {
        "version": order.version,
        "client_token": str(uuid4()),
        "warehouse_id": str(warehouse.pk) if warehouse else None,
        "lines": [
            {"order_line_id": str(line.pk), "quantity": quantity} for line in order.lines.all()
        ],
    }


def test_dispatch_and_service_delivery_post_and_reverse_with_costing(world):
    actor, company, item, warehouse, order, client, accounts = sales_state(world)
    endpoint = url(company, f"{order.pk}/fulfillments/")
    body = request_values(order, warehouse)
    oversized = {**body, "lines": [{**line, "quantity": "3"} for line in body["lines"]]}
    assert client.post(endpoint, oversized, format="json").status_code == 409
    assert not SalesFulfillment.objects.exists()
    response = client.post(endpoint, body, format="json")
    assert response.status_code == 201, response.data
    row = response.json()
    assert row["number"].startswith("SD-")
    assert row["stock_document_number"].startswith("SI-")
    assert balance(company.pk, warehouse.pk, item.pk) == 1
    posting = StockPosting.objects.get(document_id=row["stock_document_id"])
    assert net(posting.journal, accounts["issue_account_id"]) == Decimal("12.35")
    assert client.post(endpoint, body, format="json").json()["id"] == row["id"]
    assert client.post(endpoint, {**body, "note": "Different"}, format="json").status_code == 409
    assert client.get(endpoint).json()["count"] == 1
    lines = client.get(url(company, f"{order.pk}/")).json()["lines"]
    assert {line["remaining_quantity"] for line in lines} == {"2.000000"}
    cancellation = url(company, f"{order.pk}/cancel/")
    assert (
        client.post(cancellation, {"version": 1, "reason": "Cancel"}, format="json").status_code
        == 409
    )
    stock_reverse = (
        endpoint.split("sales-orders/")[0] + f"stock-documents/{row['stock_document_id']}/reverse/"
    )
    assert (
        client.post(stock_reverse, {"version": 1, "note": "Undo"}, format="json").status_code == 409
    )

    revision = current_revision(company)
    publish_revision(
        actor,
        company.pk,
        create_draft(actor, company.pk, {**revision.payload, "modules": []}, revision.version).pk,
    )
    assert client.get(endpoint).status_code == 200
    assert client.post(endpoint, request_values(order, warehouse), format="json").status_code == 403
    reversal = endpoint + f"{row['id']}/reverse/"
    reversed_row = client.post(reversal, {"reason": "Shipment entered twice"}, format="json")
    assert reversed_row.status_code == 200, reversed_row.data
    assert reversed_row.json()["status"] == "reversed"
    assert balance(company.pk, warehouse.pk, item.pk) == 2
    correction = StockPosting.objects.get(reverses=posting)
    assert net(correction.journal, accounts["issue_account_id"]) == Decimal("-12.35")
    assert (
        client.post(cancellation, {"version": 1, "reason": "Cancel"}, format="json").status_code
        == 200
    )


def test_service_quantity_limits_leave_stock_and_ledger_untouched(world):
    _, company, _, warehouse, order, client, _ = sales_state(world, stock=False)
    original_postings = StockPosting.objects.count()
    endpoint = url(company, f"{order.pk}/fulfillments/")
    assert client.post(endpoint, request_values(order, warehouse), format="json").status_code == 400
    assert (
        client.post(endpoint, request_values(order, quantity="2"), format="json").status_code == 201
    )
    assert (
        client.post(endpoint, request_values(order, quantity="2"), format="json").status_code == 409
    )
    assert client.post(endpoint, request_values(order), format="json").status_code == 201
    assert StockPosting.objects.count() == original_postings
    row = client.get(url(company, f"{order.pk}/")).json()
    assert row["lines"][0]["remaining_quantity"] == "0.000000"
    client.force_login(world[1])
    assert client.get(endpoint).status_code == 403
    assert client.post(endpoint, request_values(order), format="json").status_code == 403


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_fulfillment_cannot_exceed_the_order(world):
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent fulfillment requires PostgreSQL.")
    actor, company, _, _, order, _, _ = sales_state(world, stock=False)
    barrier = Barrier(2)
    values = [request_values(order, quantity="2") for _ in range(2)]

    def attempt(payload):
        try:
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                fulfill(actor, company.pk, order.pk, **payload)
            return True
        except SalesConflict:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, values)) == [False, True]
    assert SalesFulfillment.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_postgres_fulfillment_guards_and_linked_issue_state(world, runtime_role):
    actor, company, _, warehouse, order, _, _ = sales_state(world)
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        row, _ = fulfill(actor, company.pk, order.pk, **request_values(order, warehouse))
        with pytest.raises(IntegrityError), transaction.atomic():
            row.lines.update(quantity=Decimal("2"))
        with pytest.raises(IntegrityError), transaction.atomic():
            SalesFulfillment.objects.filter(pk=row.pk).update(
                status="reversed",
                reversed_by=actor,
                reversed_at=timezone.now(),
                reversal_reason="Unpaired",
            )
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS sale_delivery_issue_state_fk IMMEDIATE")
        with _database_scope(None):
            assert not SalesFulfillment.all_objects.exists()
            assert not SalesFulfillmentLine.all_objects.exists()
        reverse_fulfillment(actor, company.pk, order.pk, row.pk, "Paired correction")
    row.refresh_from_db()
    assert row.is_reversed and row.stock_document.is_reversed
