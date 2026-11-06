import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from rest_framework.exceptions import PermissionDenied

from foundation.models import Company, Tenant, TenantMembership, User
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import _database_scope, tenant_scope
from masters.models import Partner
from masters.services import save_master
from purchasing.fulfillment import (
    balance,
    cancel_order,
    issue_order,
    post_receipt,
    reverse_receipt,
    save_warehouse,
)
from purchasing.models import (
    DocumentCounter,
    GoodsReceipt,
    PurchaseOrder,
    PurchaseOrderLine,
    ReceiptLine,
    StockMovement,
    Warehouse,
)
from purchasing.services import RequisitionConflict, decide_requisition, submit_requisition

from .test_purchasing import draft, setup

pytestmark = pytest.mark.django_db


def prepared(world):
    owner, requester, company, item, client = setup(world)
    policy = current_revision(company)
    payload = dict(policy.payload)
    payload["modules"] = ["projects", "purchasing", "inventory"]
    publish_revision(owner, company.pk, create_draft(owner, company.pk, payload, policy.version).pk)
    partner = save_master(
        Partner, owner, company.pk, {"code": "SUP", "name": "Supplier", "is_supplier": True}
    )
    warehouse = save_warehouse(owner, company.pk, {"code": "MAIN", "name": "Main warehouse"})
    row = draft(requester, company, item)
    submit_requisition(requester, company.pk, row.pk, 1)
    decide_requisition(owner, company.pk, row.pk, 2, True)
    row.refresh_from_db()
    return owner, requester, company, item, partner, warehouse, row, client


def ordered(world):
    owner, requester, company, item, supplier, warehouse, req, client = prepared(world)
    prices = [{"line_id": str(req.lines.get().pk), "unit_price": "12.3456"}]
    order, _ = issue_order(owner, company.pk, req.pk, req.version, supplier.pk, prices)
    return owner, company, item, warehouse, order, client


def quantities(order, quantity="1"):
    return [{"line_id": str(order.lines.get().pk), "quantity": quantity}]


def test_order_receipt_reversal_api_both_modes(world, settings):
    owner, company, item, warehouse, order, client = ordered(world)
    settings.ERP_DEPLOYMENT_MODE = "standalone"
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    path = prefix + f"purchase-orders/{order.pk}/"
    data = client.get(path).json()
    assert data["total"] == "24.6912" and data["currency"] == "BDT"
    assert data["lines"][0]["outstanding_quantity"] == "2.000000"
    body = {
        "version": 1,
        "client_token": str(uuid.uuid4()),
        "warehouse_id": str(warehouse.pk),
        "lines": quantities(order),
    }
    receipt = client.post(path + "receipts/", body, format="json")
    assert receipt.status_code == 201, receipt.data
    assert client.post(path + "receipts/", body, format="json").status_code == 200
    assert StockMovement.objects.count() == 1
    assert balance(company.pk, warehouse.pk, item.pk) == 1
    assert client.get(prefix + "stock-balances/").json()["results"][0]["quantity"] == "1.000000"
    assert client.get(path).json()["lines"][0]["outstanding_quantity"] == "1.000000"
    assert (
        client.post(
            path + "receipts/", {**body, "client_token": str(uuid.uuid4())}, format="json"
        ).status_code
        == 409
    )
    row = receipt.json()
    reverse = prefix + f"purchase-receipts/{row['id']}/reverse/"
    assert (
        client.post(
            reverse, {"version": 1, "order_version": 2, "note": "Incorrect delivery"}, format="json"
        ).status_code
        == 200
    )
    assert (
        client.post(
            reverse, {"version": 1, "order_version": 2, "note": "Repeat"}, format="json"
        ).status_code
        == 409
    )
    assert balance(company.pk, warehouse.pk, item.pk) == 0
    assert StockMovement.objects.count() == 2
    assert client.get(path).json()["lines"][0]["outstanding_quantity"] == "2.000000"
    assert client.delete(path).status_code == 405
    assert client.get(prefix + "stock-movements/").json()["count"] == 2


def test_order_only_approved_exact_lines_and_retries(world):
    owner, requester, company, item, supplier, warehouse, req, _ = prepared(world)
    prices = [{"line_id": str(req.lines.get().pk), "unit_price": "1"}]
    row, created = issue_order(owner, company.pk, req.pk, 3, supplier.pk, prices)
    assert created
    again, created = issue_order(owner, company.pk, req.pk, 3, supplier.pk, prices)
    assert row.pk == again.pk and not created
    assert PurchaseOrder.objects.count() == 1
    with pytest.raises(RequisitionConflict):
        issue_order(owner, company.pk, req.pk, 3, supplier.pk, [{**prices[0], "unit_price": "2"}])
    other = draft(requester, company, item)
    with pytest.raises(ValidationError):
        issue_order(
            owner,
            company.pk,
            other.pk,
            1,
            supplier.pk,
            [{"line_id": str(other.lines.get().pk), "unit_price": "1"}],
        )
    with pytest.raises(PermissionDenied):
        issue_order(requester, company.pk, req.pk, 3, supplier.pk, prices)


@pytest.mark.parametrize("quantity", ["3", "1.5", "0", "-1", "NaN", "Infinity", "0.0000001"])
def test_invalid_over_receipts_do_not_change_stock_or_numbering(world, quantity):
    owner, company, item, warehouse, order, _ = ordered(world)
    with pytest.raises(ValidationError):
        post_receipt(
            owner, company.pk, order.pk, 1, uuid.uuid4(), warehouse.pk, quantities(order, quantity)
        )
    assert not GoodsReceipt.objects.exists() and not StockMovement.objects.exists()
    assert not DocumentCounter.objects.filter(kind="GR").exists()
    order.refresh_from_db()
    assert order.version == 1


def test_cancel_archive_and_disabled_module_history(world):
    owner, company, item, warehouse, order, client = ordered(world)
    receipt, _ = post_receipt(
        owner, company.pk, order.pk, 1, uuid.uuid4(), warehouse.pk, quantities(order)
    )
    with pytest.raises(ValidationError):
        save_warehouse(
            owner, company.pk, {"code": "MAIN", "name": "Main", "is_active": False}, warehouse.pk, 1
        )
    with pytest.raises(RequisitionConflict):
        cancel_order(owner, company.pk, order.pk, 2, "Cancel")
    revision = current_revision(company)
    payload = dict(revision.payload)
    payload["modules"] = []
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    with pytest.raises(PermissionDenied):
        post_receipt(owner, company.pk, order.pk, 2, uuid.uuid4(), warehouse.pk, quantities(order))
    reverse_receipt(owner, company.pk, receipt.pk, 1, 2, "Correct historical error")
    assert (
        cancel_order(owner, company.pk, order.pk, 3, "All receipts reversed").status == "cancelled"
    )
    save_warehouse(
        owner, company.pk, {"code": "MAIN", "name": "Archived", "is_active": False}, warehouse.pk, 1
    )
    assert balance(company.pk, warehouse.pk, item.pk) == 0


@pytest.mark.django_db(transaction=True)
def test_parallel_receipts_cannot_over_receive(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks required.")
    owner, company, item, warehouse, order, _ = ordered(world)
    line_id = order.lines.get().pk
    barrier = Barrier(2)

    def receive(_):
        connections.close_all()
        try:
            actor = User.objects.get(pk=owner.pk)
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                try:
                    post_receipt(
                        actor,
                        company.pk,
                        order.pk,
                        1,
                        uuid.uuid4(),
                        warehouse.pk,
                        [{"line_id": str(line_id), "quantity": "2"}],
                    )
                    return "posted"
                except RequisitionConflict:
                    return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(receive, [0, 1])) == ["conflict", "posted"]
    assert balance(company.pk, warehouse.pk, item.pk) == 2
    assert GoodsReceipt.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_new_tables_rls_and_composite_source_relationships(world, runtime_role):
    owner, company, item, warehouse, order, _ = ordered(world)
    receipt, _ = post_receipt(
        owner, company.pk, order.pk, 1, uuid.uuid4(), warehouse.pk, quantities(order)
    )
    tenant = Tenant.objects.create(name="Foreign customer", slug="fulfillment-foreign")
    TenantMembership.objects.create(tenant=tenant, user=owner)
    with tenant_scope(owner, tenant.pk):
        foreign = Company.objects.create(name="Foreign", slug="foreign")
    with runtime_role():
        with tenant_scope(owner, company.tenant_id):
            for model in [
                Warehouse,
                PurchaseOrder,
                PurchaseOrderLine,
                GoodsReceipt,
                ReceiptLine,
                StockMovement,
                DocumentCounter,
            ]:
                assert model.all_objects.exists()
            assert order.lines.get().company_id == company.pk
            with pytest.raises(IntegrityError), transaction.atomic():
                PurchaseOrderLine.objects.filter(order=order).update(company=world[4])
            with pytest.raises(IntegrityError), transaction.atomic():
                StockMovement.objects.filter(receipt_line__receipt=receipt).update(
                    warehouse=save_warehouse(owner, company.pk, {"code": "OTHER", "name": "Other"})
                )
        with _database_scope(None):
            for model in [
                Warehouse,
                PurchaseOrder,
                PurchaseOrderLine,
                GoodsReceipt,
                ReceiptLine,
                StockMovement,
                DocumentCounter,
            ]:
                assert not model.all_objects.exists()
        with tenant_scope(owner, tenant.pk):
            assert not PurchaseOrder.all_objects.exists()
            with pytest.raises(IntegrityError), transaction.atomic():
                GoodsReceipt.objects.create(
                    company=foreign,
                    order=order,
                    number="FORGED",
                    client_token=uuid.uuid4(),
                    creation_hash="x" * 64,
                    created_by=owner,
                )


def test_service_acceptance_does_not_create_stock_and_receipt_tokens_are_bound(world):
    from masters.models import Item
    from purchasing.services import save_requisition

    owner, requester, company, item, supplier, warehouse, _, _ = prepared(world)
    service = save_master(
        Item,
        owner,
        company.pk,
        {"code": "LABOUR", "name": "Labour", "kind": "service", "base_unit_id": item.base_unit_id},
    )
    req, _ = save_requisition(
        requester,
        company.pk,
        {"title": "Service", "lines": [{"item_id": str(service.pk), "quantity": "2"}]},
        client_token=uuid.uuid4(),
    )
    submit_requisition(requester, company.pk, req.pk, 1)
    decide_requisition(owner, company.pk, req.pk, 2, True)
    order, _ = issue_order(
        owner,
        company.pk,
        req.pk,
        3,
        supplier.pk,
        [{"line_id": str(req.lines.get().pk), "unit_price": "0"}],
    )
    revision = current_revision(company)
    payload = dict(revision.payload)
    payload["modules"] = ["purchasing"]
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    token = uuid.uuid4()
    receipt, _ = post_receipt(owner, company.pk, order.pk, 1, token, None, quantities(order))
    assert receipt.warehouse_id is None and not StockMovement.objects.exists()
    with pytest.raises(RequisitionConflict):
        post_receipt(owner, company.pk, order.pk, 1, token, None, quantities(order, "2"))
    reverse_receipt(owner, company.pk, receipt.pk, 1, 2, "Service entry error")
    assert not StockMovement.objects.exists()


def test_fulfillment_reads_and_mutations_respect_current_grants(world):
    owner, company, item, warehouse, order, client = ordered(world)
    client.force_login(world[1])
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    assert client.get(prefix + "purchase-orders/").status_code == 200
    assert client.get(prefix + "stock-balances/").status_code == 403
    assert client.post(prefix + "warehouses/", {}, format="json").status_code == 403
    assert client.post(prefix + "purchase-orders/", {}, format="json").status_code == 403
    assert (
        client.post(prefix + f"purchase-orders/{order.pk}/receipts/", {}, format="json").status_code
        == 403
    )
    assert (
        client.post(
            prefix + f"purchase-receipts/{uuid.uuid4()}/reverse/", {}, format="json"
        ).status_code
        == 403
    )
    client.force_login(owner)
    assert (
        client.post(
            prefix + f"purchase-orders/{order.pk}/receipts/",
            {
                "version": 1,
                "client_token": str(uuid.uuid4()),
                "lines": quantities(order),
                "warehouse_id": str(warehouse.pk),
                "actor": str(owner.pk),
            },
            format="json",
        ).status_code
        == 400
    )
    assert client.get(prefix + "purchase-orders/?unexpected=1").status_code == 400


@pytest.mark.django_db(transaction=True)
def test_parallel_receipt_reversal_has_one_compensating_effect(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks required.")
    owner, company, item, warehouse, order, _ = ordered(world)
    receipt, _ = post_receipt(
        owner, company.pk, order.pk, 1, uuid.uuid4(), warehouse.pk, quantities(order)
    )
    barrier = Barrier(2)

    def reverse(_):
        connections.close_all()
        try:
            actor = User.objects.get(pk=owner.pk)
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                try:
                    reverse_receipt(actor, company.pk, receipt.pk, 1, 2, "Duplicate reversal race")
                    return "reversed"
                except RequisitionConflict:
                    return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reverse, [0, 1])) == ["conflict", "reversed"]
    assert StockMovement.objects.count() == 2
    assert balance(company.pk, warehouse.pk, item.pk) == 0


def test_native_warehouse_admin_reuses_versioned_command(world):
    owner, company, item, warehouse, order, client = ordered(world)
    path = f"/admin/purchasing/warehouse/{warehouse.pk}/change/?tenant={company.tenant_id}"
    assert client.get(path).status_code == 200
    response = client.post(
        path,
        {"name": "Admin warehouse edit", "is_active": "on", "expected_version": 1, "_save": "Save"},
    )
    assert response.status_code == 302
    warehouse.refresh_from_db()
    assert warehouse.name == "Admin warehouse edit" and warehouse.version == 2
    client.post(
        path, {"name": "Stale overwrite", "is_active": "on", "expected_version": 1, "_save": "Save"}
    )
    warehouse.refresh_from_db()
    assert warehouse.name == "Admin warehouse edit" and warehouse.version == 2
