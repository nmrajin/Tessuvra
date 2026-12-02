from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import connection, connections
from django.utils import timezone

from accounting.models import Account
from accounting.services import save_account
from foundation.tenancy import tenant_scope
from purchasing.fulfillment import save_warehouse
from purchasing.inventory import post_document
from purchasing.stock_corrections import bucket_movements, movement_snapshot, post_correction
from sales.models import SalesReservation
from sales.reservations import allocate, reserve
from sales.services import SalesConflict, confirm

from .test_sales import url
from .test_sales_fulfillment import sales_state
from .test_sales_reservations import lapse

pytestmark = pytest.mark.django_db


def stocked(actor, company, item, code, quantity):
    """A new warehouse holding the given opening quantity (the main warehouse keeps its 2)."""
    warehouse = save_warehouse(actor, company.pk, {"code": code, "name": f"Warehouse {code}"})
    equity = Account.objects.filter(company=company, code="OPEN").first() or save_account(
        actor,
        company.pk,
        {"code": "OPEN", "name": "Opening equity", "kind": "equity", "is_active": True},
    )
    last, _ = movement_snapshot(bucket_movements(company.pk, warehouse.pk, item.pk))
    post_correction(
        actor,
        company.pk,
        "opening",
        uuid4(),
        warehouse.pk,
        [
            {
                "item_id": str(item.pk),
                "expected_movement_id": str(last) if last else None,
                "counted_quantity": str(quantity),
                "entered_value": "10",
            }
        ],
        "Opening balance",
        offset_account_id=equity.pk,
    )
    return warehouse


def big_order(actor, company, item, customer_id, quantity="20"):
    order, _ = confirm(
        actor,
        company.pk,
        customer_id,
        uuid4(),
        [{"item_id": str(item.pk), "quantity": quantity, "unit_price": "20"}],
    )
    return order, order.lines.get(item=item)


def allocation(line, quantity, token=None, **extra):
    return {
        "order_line_id": str(line.pk),
        "quantity": str(quantity),
        "allocation_token": str(token or uuid4()),
        **extra,
    }


def path_for(company, order):
    return url(company, f"{order.pk}/reservations/allocate/")


def amounts(response):
    assert response.status_code in (200, 201), response.data
    return [(row["warehouse_code"], row["quantity"]) for row in response.json()["results"]]


def test_allocation_fills_the_warehouse_with_most_stock_first(world):
    actor, company, item, _, first, client, _ = sales_state(world)
    stocked(actor, company, item, "W-A", 3)
    stocked(actor, company, item, "W-B", 7)
    order, line = big_order(actor, company, item, first.customer_id)
    response = client.post(path_for(company, order), allocation(line, 8), format="json")
    assert response.status_code == 201, response.data
    assert amounts(response) == [("W-B", "7.000000"), ("W-A", "1.000000")]
    tokens = {row["allocation_token"] for row in response.json()["results"]}
    assert len(tokens) == 1 and None not in tokens
    replay = client.post(path_for(company, order), allocation(line, 8, tokens.pop()), format="json")
    assert replay.status_code == 200 and amounts(replay) == amounts(response)
    assert [r["id"] for r in replay.json()["results"]] == [
        r["id"] for r in response.json()["results"]
    ]
    listed = client.get(url(company, f"{order.pk}/reservations/")).json()["results"]
    assert sorted(row["held_quantity"] for row in listed) == ["1.000000", "7.000000"]


def test_equal_availability_goes_to_the_lower_warehouse_code(world):
    actor, company, item, _, first, client, _ = sales_state(world)
    stocked(actor, company, item, "T-B", 3)
    stocked(actor, company, item, "T-A", 3)
    order, line = big_order(actor, company, item, first.customer_id)
    response = client.post(path_for(company, order), allocation(line, 4), format="json")
    assert amounts(response) == [("T-A", "3.000000"), ("T-B", "1.000000")]


def test_short_stock_rejects_the_whole_request(world):
    actor, company, item, _, first, client, _ = sales_state(world)
    stocked(actor, company, item, "W-A", 3)
    order, line = big_order(actor, company, item, first.customer_id)
    places = line.unit.decimal_places
    response = client.post(path_for(company, order), allocation(line, 6), format="json")
    assert response.status_code == 409
    assert f"Only {Decimal(5):.{places}f}" in str(response.data)
    assert not SalesReservation.objects.exists()


def test_replay_returns_the_original_rows_even_after_stock_changed(world):
    actor, company, item, _, first, client, _ = sales_state(world)
    source = stocked(actor, company, item, "W-B", 7)
    order, line = big_order(actor, company, item, first.customer_id)
    path = path_for(company, order)
    body = allocation(line, 3)
    created = client.post(path, body, format="json")
    assert created.status_code == 201, created.data
    post_document(
        actor,
        company.pk,
        "issue",
        uuid4(),
        [{"item_id": str(item.pk), "quantity": "4"}],
        "Remove stock after allocating",
        source_warehouse_id=source.pk,
    )
    replay = client.post(path, body, format="json")
    assert replay.status_code == 200, replay.data
    assert [row["id"] for row in replay.json()["results"]] == [
        row["id"] for row in created.json()["results"]
    ]
    assert SalesReservation.objects.count() == 1
    different = client.post(path, {**body, "quantity": "2"}, format="json")
    assert different.status_code == 409
    assert SalesReservation.objects.count() == 1


def test_allocation_token_cannot_reuse_a_plain_reservation_token(world):
    actor, company, item, warehouse, first, client, _ = sales_state(world)
    order, line = big_order(actor, company, item, first.customer_id)
    token = uuid4()
    reserve(actor, company.pk, order.pk, line.pk, warehouse.pk, "1", token)
    response = client.post(path_for(company, order), allocation(line, 1, token), format="json")
    assert response.status_code == 409
    assert SalesReservation.objects.count() == 1


def test_warehouse_with_an_active_hold_is_skipped(world):
    actor, company, item, _, first, client, _ = sales_state(world)
    holder = stocked(actor, company, item, "W-B", 7)
    stocked(actor, company, item, "W-A", 3)
    order, line = big_order(actor, company, item, first.customer_id)
    reserve(actor, company.pk, order.pk, line.pk, holder.pk, "2", uuid4())
    response = client.post(path_for(company, order), allocation(line, 4), format="json")
    rows = amounts(response)
    assert rows[0] == ("W-A", "3.000000") and "W-B" not in [code for code, _ in rows]
    assert sum(Decimal(value) for _, value in rows) == 4


def test_lapsed_hold_is_released_and_its_warehouse_becomes_a_candidate(world):
    actor, company, item, _, first, client, _ = sales_state(world)
    holder = stocked(actor, company, item, "W-B", 7)
    order, line = big_order(actor, company, item, first.customer_id)
    old, _ = reserve(
        actor,
        company.pk,
        order.pk,
        line.pk,
        holder.pk,
        "2",
        uuid4(),
        timezone.now() + timedelta(hours=1),
    )
    lapse(old.pk)
    response = client.post(path_for(company, order), allocation(line, 5), format="json")
    assert amounts(response) == [("W-B", "5.000000")]
    old.refresh_from_db()
    assert old.released_by_id == actor.pk and old.release_reason.startswith("Expired at ")
    assert SalesReservation.objects.filter(released_at__isnull=True).count() == 1


def test_allocation_cannot_exceed_the_unreserved_order_quantity(world):
    actor, company, item, _, first, client, _ = sales_state(world)
    stocked(actor, company, item, "W-B", 7)
    order, line = big_order(actor, company, item, first.customer_id, "5")
    path = path_for(company, order)
    assert client.post(path, allocation(line, 3), format="json").status_code == 201
    over = client.post(path, allocation(line, 3), format="json")
    assert over.status_code == 409
    assert "remaining unreserved" in str(over.data)
    assert SalesReservation.objects.count() == 1


def test_stock_held_for_other_orders_is_not_available(world):
    actor, company, item, _, first, client, _ = sales_state(world)
    holder = stocked(actor, company, item, "W-B", 7)
    stocked(actor, company, item, "W-A", 3)
    other, other_line = big_order(actor, company, item, first.customer_id)
    reserve(actor, company.pk, other.pk, other_line.pk, holder.pk, "6", uuid4())
    order, line = big_order(actor, company, item, first.customer_id)
    path = path_for(company, order)
    response = client.post(path, allocation(line, 6), format="json")
    split = dict(amounts(response))
    assert split["W-A"] == "3.000000" and split["W-B"] == "1.000000"
    assert sum(Decimal(value) for value in split.values()) == 6
    assert client.post(path, allocation(line, 6), format="json").status_code == 409


def test_allocation_requires_the_reserve_grant(world):
    actor, company, item, _, first, client, _ = sales_state(world)
    order, line = big_order(actor, company, item, first.customer_id)
    client.force_login(world[1])
    response = client.post(path_for(company, order), allocation(line, 1), format="json")
    assert response.status_code == 403
    assert not SalesReservation.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_postgres_competing_allocations_cannot_overbook_stock(world):
    if connection.vendor != "postgresql":
        pytest.skip("Company row locks require PostgreSQL.")
    actor, company, item, _, first, _, _ = sales_state(world)
    stocked(actor, company, item, "W-A", 1)
    jobs = [big_order(actor, company, item, first.customer_id, "3") for _ in range(2)]
    barrier = Barrier(2)

    def attempt(job):
        order, line = job
        try:
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                allocate(actor, company.pk, order.pk, line.pk, "3", uuid4())
            return True
        except SalesConflict:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(attempt, jobs)) == [False, True]
    rows = SalesReservation.objects.all()
    assert sum(row.quantity for row in rows) == 3 and rows.count() == 2
