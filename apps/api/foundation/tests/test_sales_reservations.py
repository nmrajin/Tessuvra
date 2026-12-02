from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.utils import timezone

from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import tenant_scope
from purchasing.fulfillment import save_warehouse
from purchasing.models import StockMovement
from purchasing.services import RequisitionConflict
from sales.models import SalesFulfillmentLine, SalesReservation
from sales.reservations import for_delivery, reserve
from sales.services import SalesConflict, confirm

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


def expiring(line, warehouse, **extra):
    body = reservation_payload(line, warehouse, **extra)
    return {**body, "expires_at": (timezone.now() + timedelta(hours=1)).isoformat()}


def lapse(reservation_id):
    """Backdate a hold; inserts with a past expiry are rejected, so bypass the trigger."""
    when = timezone.now() - timedelta(minutes=5)
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL session_replication_role = replica")
        try:
            SalesReservation.all_objects.filter(pk=reservation_id).update(expires_at=when)
        finally:
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL session_replication_role = origin")


def balances(client, prefix, item):
    response = client.get(prefix + f"stock-balances/?item_id={item.pk}")
    assert response.status_code == 200, response.data
    row = response.json()["results"][0]
    return [row[key] for key in ["quantity", "reserved_quantity", "available_quantity"]]


def test_expired_hold_lapses_and_frees_stock_everywhere(world):
    actor, company, item, warehouse, first, client, _ = sales_state(world)
    line = first.lines.get(item=item)
    base = url(company, f"{first.pk}/")
    path = base + "reservations/"
    prefix = base.split("sales-orders/")[0]
    held = client.post(path, expiring(line, warehouse), format="json")
    assert held.status_code == 201, held.data
    assert held.json()["expired"] is False and held.json()["expires_at"]
    assert balances(client, prefix, item) == ["2.000000", "2.000000", "0.000000"]
    lapse(held.json()["id"])

    listed = client.get(path).json()["results"][0]
    assert listed["expired"] is True and listed["held_quantity"] == "0.000000"
    assert listed["released_at"] is None
    assert balances(client, prefix, item) == ["2.000000", "0.000000", "2.000000"]

    second, _ = confirm(
        actor,
        company.pk,
        first.customer_id,
        uuid4(),
        [{"item_id": str(item.pk), "quantity": "2", "unit_price": "20"}],
    )
    other = client.post(
        url(company, f"{second.pk}/reservations/"),
        reservation_payload(second.lines.get(item=item), warehouse),
        format="json",
    )
    assert other.status_code == 201, other.data
    issue = {
        "kind": "issue",
        "client_token": str(uuid4()),
        "source_warehouse_id": str(warehouse.pk),
        "lines": [{"item_id": str(item.pk), "quantity": "1"}],
        "reason": "Independent stock issue",
    }
    assert client.post(prefix + "stock-documents/", issue, format="json").status_code == 409
    release = url(company, f"{second.pk}/reservations/{other.json()['id']}/release/")
    assert client.post(release, {"reason": "Not needed"}, format="json").status_code == 200
    issued = client.post(prefix + "stock-documents/", issue, format="json")
    assert issued.status_code == 201, issued.data


def test_delivery_ignores_an_expired_hold(world):
    actor, company, item, warehouse, order, client, _ = sales_state(world)
    line = order.lines.get(item=item)
    base = url(company, f"{order.pk}/")
    hold = client.post(base + "reservations/", expiring(line, warehouse), format="json").json()
    elsewhere = save_warehouse(actor, company.pk, {"code": "OTHER", "name": "Other warehouse"})
    quantities = {str(line.pk): Decimal(2)}
    with pytest.raises(SalesConflict):
        for_delivery([line], quantities, {}, str(elsewhere.pk))
    lapse(hold["id"])
    assert for_delivery([line], quantities, {}, str(elsewhere.pk)) == {}
    assert for_delivery([line], quantities, {}, str(warehouse.pk)) == {}

    shipment = client.post(base + "fulfillments/", request_values(order, warehouse), format="json")
    assert shipment.status_code == 201, shipment.data
    assert shipment.json()["lines"][0]["reserved_quantity"] == "0.000000"
    assert not SalesFulfillmentLine.objects.filter(reservation__isnull=False).exists()


def test_reserving_again_releases_the_expired_hold(world):
    actor, company, item, warehouse, order, client, _ = sales_state(world)
    line = order.lines.get(item=item)
    path = url(company, f"{order.pk}/reservations/")
    first = client.post(path, expiring(line, warehouse), format="json").json()
    conflict = client.post(path, reservation_payload(line, warehouse), format="json")
    assert conflict.status_code == 409
    lapse(first["id"])
    second = client.post(path, reservation_payload(line, warehouse, "1"), format="json")
    assert second.status_code == 201, second.data
    assert second.json()["expires_at"] is None and second.json()["expired"] is False
    old = SalesReservation.objects.get(pk=first["id"])
    assert old.released_by_id == actor.pk and old.release_reason.startswith("Expired at ")
    assert SalesReservation.objects.filter(released_at__isnull=True).count() == 1


def test_expiry_input_validation_and_retry_conflict(world):
    _, company, item, warehouse, order, client, _ = sales_state(world)
    line = order.lines.get(item=item)
    path = url(company, f"{order.pk}/reservations/")
    past = {
        **reservation_payload(line, warehouse),
        "expires_at": (timezone.now() - timedelta(minutes=1)).isoformat(),
    }
    assert client.post(path, past, format="json").status_code == 400
    assert not SalesReservation.objects.exists()
    body = expiring(line, warehouse)
    created = client.post(path, body, format="json")
    assert created.status_code == 201, created.data
    assert created.json()["expires_at"] and created.json()["expired"] is False
    assert client.post(path, body, format="json").json()["id"] == created.json()["id"]
    later = (timezone.now() + timedelta(hours=2)).isoformat()
    assert client.post(path, {**body, "expires_at": later}, format="json").status_code == 409
    assert client.post(path, {**body, "expires_at": None}, format="json").status_code == 409


def test_reversal_succeeds_after_the_consumed_hold_expires(world):
    _, company, item, warehouse, order, client, _ = sales_state(world)
    line = order.lines.get(item=item)
    base = url(company, f"{order.pk}/")
    hold = client.post(base + "reservations/", expiring(line, warehouse), format="json").json()
    shipment = client.post(base + "fulfillments/", request_values(order, warehouse), format="json")
    assert shipment.status_code == 201, shipment.data
    assert shipment.json()["lines"][0]["reserved_quantity"] == "1.000000"
    lapse(hold["id"])
    reversal = base + f"fulfillments/{shipment.json()['id']}/reverse/"
    response = client.post(reversal, {"reason": "Return dispatch to order"}, format="json")
    assert response.status_code == 200, response.data


@pytest.mark.django_db(transaction=True)
def test_postgres_rejects_past_expiry_and_expiry_edits(world, runtime_role):
    actor, company, item, warehouse, order, _, _ = sales_state(world)
    line = order.lines.get(item=item)
    with runtime_role():
        with tenant_scope(actor, company.tenant_id):
            with pytest.raises(IntegrityError, match="expiry"), transaction.atomic():
                SalesReservation.objects.create(
                    company=company,
                    order_line=line,
                    warehouse=warehouse,
                    quantity=1,
                    client_token=uuid4(),
                    creation_hash="direct",
                    created_by=actor,
                    expires_at=timezone.now() - timedelta(minutes=1),
                )
            row, _ = reserve(
                actor,
                company.pk,
                order.pk,
                line.pk,
                warehouse.pk,
                "1",
                uuid4(),
                timezone.now() + timedelta(hours=1),
            )
            with pytest.raises(IntegrityError, match="retain"), transaction.atomic():
                SalesReservation.objects.filter(pk=row.pk).update(
                    expires_at=timezone.now() + timedelta(days=1)
                )


def test_retry_of_a_created_hold_survives_its_expiry(world):
    _, company, item, warehouse, order, client, _ = sales_state(world)
    line = order.lines.get(item=item)
    path = url(company, f"{order.pk}/reservations/")
    body = expiring(line, warehouse)
    created = client.post(path, body, format="json")
    assert created.status_code == 201, created.data
    lapse(created.json()["id"])
    retry = client.post(path, body, format="json")
    assert retry.status_code == 200, retry.data
    assert retry.json()["id"] == created.json()["id"]
    assert SalesReservation.objects.count() == 1
