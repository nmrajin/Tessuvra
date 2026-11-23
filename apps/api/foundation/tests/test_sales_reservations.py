from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, connections, transaction

from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import tenant_scope
from purchasing.fulfillment import save_warehouse
from purchasing.models import StockMovement
from purchasing.services import RequisitionConflict
from sales.models import SalesReservation
from sales.reservations import reserve
from sales.services import confirm

from .test_sales import url
from .test_sales_fulfillment import request_values, sales_state

pytestmark = pytest.mark.django_db


def reservation_payload(line, warehouse, quantity="2"):
    return {
        "order_line_id": str(line.pk),
        "warehouse_id": str(warehouse.pk),
        "quantity": quantity,
        "client_token": str(uuid4()),
    }


def test_reservation_protects_stock_and_follows_partial_dispatch_and_reversal(world):
    actor, company, item, warehouse, order, client, _ = sales_state(world)
    line = order.lines.get(item=item)
    base = url(company, f"{order.pk}/")
    path = base + "reservations/"
    prefix = base.split("sales-orders/")[0]
    body = reservation_payload(line, warehouse)

    def quantities():
        response = client.get(prefix + f"stock-balances/?item_id={item.pk}")
        assert response.status_code == 200, response.data
        row = response.json()["results"][0]
        return [row[key] for key in ["quantity", "reserved_quantity", "available_quantity"]]

    def submit(endpoint, data):
        return client.post(endpoint, data, format="json")

    service_line = order.lines.exclude(pk=line.pk).get()
    assert submit(path, reservation_payload(service_line, warehouse)).status_code == 400
    held = submit(path, body)
    assert held.status_code == 201, held.data
    hold_id = held.json()["id"]
    assert submit(path, body).json()["id"] == hold_id
    assert submit(path, {**body, "quantity": "1"}).status_code == 409
    assert quantities() == ["2.000000", "2.000000", "0.000000"]
    issue = {
        "kind": "issue",
        "client_token": str(uuid4()),
        "source_warehouse_id": str(warehouse.pk),
        "lines": [{"item_id": str(item.pk), "quantity": "1"}],
        "reason": "Independent stock issue",
    }
    assert submit(prefix + "stock-documents/", issue).status_code == 409
    other_warehouse = save_warehouse(
        actor, company.pk, {"code": "OTHER", "name": "Other warehouse"}
    )
    wrong = submit(base + "fulfillments/", request_values(order, other_warehouse, "2"))
    assert wrong.status_code == 409 and "warehouse" in str(wrong.data)
    shipment = submit(base + "fulfillments/", request_values(order, warehouse))
    assert shipment.status_code == 201, shipment.data
    assert shipment.json()["lines"][0]["reserved_quantity"] == "1.000000"
    assert client.get(path).json()["results"][0]["held_quantity"] == "1.000000"
    assert quantities() == ["1.000000", "1.000000", "0.000000"]

    reversal = base + f"fulfillments/{shipment.json()['id']}/reverse/"
    assert submit(reversal, {"reason": "Return dispatch to order"}).status_code == 200
    assert quantities() == ["2.000000", "2.000000", "0.000000"]
    release = path + f"{hold_id}/release/"
    reason = {"reason": "Customer changed their plans"}
    assert submit(release, reason).status_code == 200
    assert submit(release, reason).status_code == 200
    assert quantities() == ["2.000000", "0.000000", "2.000000"]

    assert submit(path, reservation_payload(line, warehouse)).status_code == 201
    config = current_revision(company)
    disabled = create_draft(actor, company.pk, {**config.payload, "modules": []}, config.version)
    publish_revision(actor, company.pk, disabled.pk)
    assert submit(path, reservation_payload(line, warehouse)).status_code == 403
    assert client.get(path).status_code == 200
    assert submit(base + "cancel/", {"version": order.version, **reason}).status_code == 200
    assert all(row["released_at"] for row in client.get(path).json()["results"])
    assert quantities() == ["2.000000", "0.000000", "2.000000"]


@pytest.mark.django_db(transaction=True)
def test_postgres_reservations_cannot_overbook_stock_across_orders(world):
    if connection.vendor != "postgresql":
        pytest.skip("Company row locks require PostgreSQL.")
    actor, company, item, warehouse, first, _, _ = sales_state(world)
    second, _ = confirm(
        actor,
        company.pk,
        first.customer_id,
        uuid4(),
        [{"item_id": str(item.pk), "quantity": "2", "unit_price": "20"}],
    )
    barrier = Barrier(2)
    jobs = [(order.pk, order.lines.get(item=item).pk) for order in [first, second]]

    def attempt(job):
        order_id, line_id = job
        try:
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                reserve(actor, company.pk, order_id, line_id, warehouse.pk, "2", uuid4())
            return True
        except RequisitionConflict:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(attempt, jobs)) == [False, True]
    assert SalesReservation.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_postgres_reservation_scope_and_deferred_protection(world, runtime_role):
    actor, company, item, warehouse, order, _, _ = sales_state(world)
    line = order.lines.get(item=item)
    source = StockMovement.objects.get(company=company, item=item, kind="receipt")
    with runtime_role():
        with tenant_scope(actor, company.tenant_id):
            row, _ = reserve(actor, company.pk, order.pk, line.pk, warehouse.pk, "2", uuid4())
            with pytest.raises(IntegrityError, match="retain"), transaction.atomic():
                SalesReservation.objects.filter(pk=row.pk).update(quantity=1)
        assert not SalesReservation.all_objects.exists()

        with pytest.raises(IntegrityError, match="Movement takes stock held"), transaction.atomic():
            with tenant_scope(actor, company.tenant_id):
                StockMovement.objects.create(
                    company=company,
                    receipt_line_id=source.receipt_line_id,
                    warehouse=warehouse,
                    item=item,
                    unit_id=source.unit_id,
                    quantity=-source.quantity,
                    kind="reversal",
                    actor=actor,
                )
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS sales_reservation_stock_guard IMMEDIATE")
