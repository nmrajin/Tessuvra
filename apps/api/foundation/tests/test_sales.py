import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from django.db import IntegrityError, connection, connections, transaction

from accounting.models import JournalEntry
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import _database_scope, tenant_scope
from masters.models import Partner
from masters.services import save_master
from purchasing.models import DocumentCounter, StockMovement
from sales.models import SalesOrder, SalesOrderLine
from sales.services import confirm

from .test_purchasing import setup

pytestmark = pytest.mark.django_db


def configured(world):
    owner, requester, company, item, client = setup(world)
    revision = current_revision(company)
    payload = {**revision.payload, "modules": ["projects", "sales"]}
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    customer = save_master(
        Partner, owner, company.pk, {"code": "BUY", "name": "Buyer One", "is_customer": True}
    )
    values = {
        "customer_id": str(customer.pk),
        "client_token": str(uuid.uuid4()),
        "reference": "Buyer-001",
        "lines": [{"item_id": str(item.pk), "quantity": "3", "unit_price": "0.1234"}],
    }
    return owner, requester, company, item, customer, client, values


def url(company, suffix=""):
    return f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/sales-orders/{suffix}"


@pytest.mark.parametrize("mode", ["saas", "standalone"])
def test_confirm_sales_order_retry_and_cancellation_preserve_history(world, settings, mode):
    owner, requester, company, item, customer, client, values = configured(world)
    settings.ERP_DEPLOYMENT_MODE = mode
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    created = client.post(url(company), values, format="json")
    assert created.status_code == 201, created.data
    row = created.json()
    assert row["status"] == "confirmed" and row["total"] == "0.3702"
    assert row["number"].endswith("-000001")
    assert row["lines"][0]["snapshot"]["unit_code"] == item.base_unit.code
    same = client.post(url(company), values, format="json")
    assert same.status_code == 200 and same.json()["id"] == row["id"]
    assert (
        client.post(url(company), {**values, "reference": "Different"}, format="json").status_code
        == 409
    )
    assert (
        client.post(
            url(company), {**values, "client_token": str(uuid.uuid4())}, format="json"
        ).status_code
        == 409
    )
    assert not StockMovement.objects.exists() and not JournalEntry.objects.exists()
    updated = save_master(
        Partner,
        owner,
        company.pk,
        {"code": customer.code, "name": "Buyer New", "is_customer": True},
        record_id=customer.pk,
        expected_version=customer.version,
    )
    assert updated.name != row["customer_snapshot"]["name"]
    client.force_login(requester)
    assert client.get(url(company)).status_code == 403
    client.force_login(owner)
    assert client.get(url(company), {"search": "Buyer One"}).json()["count"] == 1
    revision = current_revision(company)
    payload = {**revision.payload, "modules": []}
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    assert (
        client.post(
            url(company),
            {**values, "client_token": str(uuid.uuid4()), "reference": "ANOTHER"},
            format="json",
        ).status_code
        == 403
    )
    cancel_url = url(company, f"{row['id']}/cancel/")
    assert (
        client.post(
            cancel_url, {"version": 9, "reason": "Customer request"}, format="json"
        ).status_code
        == 409
    )
    cancelled = client.post(cancel_url, {"version": 1, "reason": "Customer request"}, format="json")
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["total"] == row["total"]
    assert (
        client.post(
            cancel_url, {"version": 1, "reason": "Customer request"}, format="json"
        ).status_code
        == 200
    )


def test_sales_validation_does_not_allocate_numbers_or_accept_foreign_master_rows(world):
    owner, _, company, item, _, client, values = configured(world)
    foreign = save_master(
        Partner,
        world[2],
        world[4].pk,
        {"code": "OTHER", "name": "Other buyer", "is_customer": True},
    )
    assert (
        client.post(
            url(company), {**values, "customer_id": str(foreign.pk)}, format="json"
        ).status_code
        == 404
    )
    assert (
        client.post(
            url(company), {**values, "lines": [values["lines"][0]] * 2}, format="json"
        ).status_code
        == 400
    )
    assert (
        client.post(
            url(company),
            {**values, "lines": [{**values["lines"][0], "quantity": "1.5"}]},
            format="json",
        ).status_code
        == 400
    )
    assert (
        not SalesOrder.objects.exists() and not DocumentCounter.objects.filter(kind="SO").exists()
    )


@pytest.mark.django_db(transaction=True)
def test_postgres_sales_confirmed_orders_and_lines_are_guarded(world, runtime_role):
    owner, _, company, _, _, _, values = configured(world)
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        order, _ = confirm(owner, company.pk, **values)
        with pytest.raises(IntegrityError), transaction.atomic():
            SalesOrder.objects.filter(pk=order.pk).update(total=Decimal("1"))
        with pytest.raises(IntegrityError), transaction.atomic():
            SalesOrderLine.objects.filter(order=order).update(quantity=4)
        with _database_scope(None):
            assert not SalesOrder.all_objects.exists() and not SalesOrderLine.all_objects.exists()


@pytest.mark.django_db(transaction=True)
def test_postgres_sales_retries_create_one_order_under_concurrency(world):
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent sales numbering requires PostgreSQL.")
    owner, _, company, _, _, _, values = configured(world)
    barrier = Barrier(2)

    def attempt(_):
        try:
            barrier.wait(timeout=10)
            with tenant_scope(owner, company.tenant_id):
                order, created = confirm(owner, company.pk, **values)
                return order.pk, created
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert results[0][0] == results[1][0]
    assert sum(created for _, created in results) == 1
    assert DocumentCounter.objects.get(kind="SO").value == 1
