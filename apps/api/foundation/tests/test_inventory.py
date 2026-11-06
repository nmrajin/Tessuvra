import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from rest_framework.exceptions import NotFound, PermissionDenied

from foundation.models import CompanyRole, Membership, Tenant, TenantMembership, User
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import _database_scope, tenant_scope
from masters.models import Item
from masters.services import save_master
from purchasing.fulfillment import balance, post_receipt, reverse_receipt, save_warehouse
from purchasing.inventory import post_document, returned_quantities, reverse_document
from purchasing.models import DocumentCounter, StockDocument, StockDocumentLine, StockMovement
from purchasing.services import RequisitionConflict

from .test_fulfillment import ordered, quantities

pytestmark = pytest.mark.django_db


def stock(world):
    actor, company, item, warehouse, order, client = ordered(world)
    receipt, _ = post_receipt(
        actor, company.pk, order.pk, 1, uuid.uuid4(), warehouse.pk, quantities(order, "2")
    )
    destination = save_warehouse(actor, company.pk, {"code": "SECOND", "name": "Second warehouse"})
    return actor, company, item, warehouse, destination, order, receipt, client


def post(state, kind="issue", quantity="1", **changes):
    actor, company, item, warehouse, destination, order, receipt, client = state
    values = {
        "kind": kind,
        "client_token": uuid.uuid4(),
        "reason": "Operational stock movement",
        "lines": [{"item_id": str(item.pk), "quantity": quantity}],
        "source_warehouse_id": warehouse.pk,
    }
    if kind == "transfer":
        values["destination_warehouse_id"] = destination.pk
    if kind == "supplier_return":
        receipt.refresh_from_db()
        values.update(
            source_warehouse_id=None,
            receipt_id=receipt.pk,
            receipt_version=receipt.version,
            lines=[{"receipt_line_id": str(receipt.lines.get().pk), "quantity": quantity}],
        )
    values.update(changes)
    return post_document(actor, company.pk, **values)


def test_transfer_issue_and_reversals_preserve_quantity_history(world):
    state = stock(world)
    actor, company, item, source, destination, order, receipt, client = state
    transfer, _ = post(state, "transfer", "2")
    assert transfer.entries.count() == 2
    assert balance(company.pk, source.pk, item.pk) == 0
    assert balance(company.pk, destination.pk, item.pk) == 2
    issue, _ = post(state, "issue", source_warehouse_id=destination.pk)
    with pytest.raises(RequisitionConflict):
        reverse_document(actor, company.pk, transfer.pk, 1, "Destination stock was consumed")
    assert StockMovement.objects.count() == 4
    reverse_document(actor, company.pk, issue.pk, 1, "Issue entered in error")
    reverse_document(actor, company.pk, transfer.pk, 1, "Restore source warehouse")
    assert balance(company.pk, source.pk, item.pk) == 2
    assert balance(company.pk, destination.pk, item.pk) == 0
    assert StockMovement.objects.count() == 7
    with pytest.raises(RequisitionConflict):
        reverse_document(actor, company.pk, transfer.pk, 1, "Repeat reversal")


def test_return_limits_receipt_reversal_dependency_and_order_commitment(world):
    state = stock(world)
    actor, company, item, source, destination, order, receipt, client = state
    row, _ = post(state, "supplier_return")
    assert balance(company.pk, source.pk, item.pk) == 1
    assert returned_quantities(receipt.pk)[str(receipt.lines.get().pk)] == 1
    with pytest.raises(ValidationError):
        post(state, "supplier_return", "2")
    receipt.refresh_from_db()
    with pytest.raises(RequisitionConflict, match="supplier returns"):
        reverse_receipt(actor, company.pk, receipt.pk, receipt.version, 2, "Remove original")
    path = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    detail = client.get(path + f"purchase-orders/{order.pk}/").json()
    assert detail["lines"][0]["outstanding_quantity"] == "0.000000"
    source_data = client.get(path + f"purchase-receipts/{receipt.pk}/return-source/").json()
    assert source_data["lines"][0]["returnable_quantity"] == "1.000000"
    reverse_document(actor, company.pk, row.pk, 1, "Return entry corrected")
    assert balance(company.pk, source.pk, item.pk) == 2
    receipt.refresh_from_db()
    reverse_receipt(
        actor, company.pk, receipt.pk, receipt.version, 2, "Remove original after correction"
    )
    assert balance(company.pk, source.pk, item.pk) == 0


@pytest.mark.parametrize("kind", ["transfer", "issue", "supplier_return"])
def test_document_retries_are_actor_and_content_bound(world, kind):
    state = stock(world)
    token = uuid.uuid4()
    row, created = post(state, kind, client_token=token)
    again, created_again = post(state, kind, client_token=token)
    assert created and not created_again and row.pk == again.pk
    assert StockDocument.objects.count() == 1
    with pytest.raises(RequisitionConflict):
        post(state, kind, client_token=token, reason="Different content")


@pytest.mark.parametrize("quantity", ["3", "1.1", "0", "-1", "NaN", "Infinity", "0.0000001"])
def test_invalid_or_excess_stock_has_no_partial_effect(world, quantity):
    state = stock(world)
    expected = RequisitionConflict if quantity == "3" else ValidationError
    with pytest.raises(expected):
        post(state, "transfer", quantity)
    assert not StockDocument.objects.exists() and not StockDocumentLine.objects.exists()
    assert StockMovement.objects.count() == 1
    assert not DocumentCounter.objects.filter(kind="ST").exists()


def test_scope_service_duplicate_archived_and_same_warehouse_inputs(world):
    state = stock(world)
    actor, company, item, source, destination, order, receipt, client = state
    with pytest.raises(ValidationError):
        post(state, "transfer", destination_warehouse_id=source.pk)
    with pytest.raises(ValidationError):
        post(state, "issue", lines=[{"item_id": str(item.pk), "quantity": "1"}] * 2)
    service = save_master(
        Item,
        actor,
        company.pk,
        {"code": "SVC", "name": "Service", "kind": "service", "base_unit_id": item.base_unit_id},
    )
    with pytest.raises(ValidationError):
        post(state, "issue", lines=[{"item_id": str(service.pk), "quantity": "1"}])
    save_warehouse(
        actor,
        company.pk,
        {"code": destination.code, "name": destination.name, "is_active": False},
        destination.pk,
        1,
    )
    from django.http import Http404

    with pytest.raises(Http404):
        post(state, "transfer")
    with pytest.raises(NotFound):
        post_document(
            actor,
            world[4].pk,
            "issue",
            uuid.uuid4(),
            [{"item_id": str(item.pk), "quantity": "1"}],
            "Foreign company",
            source_warehouse_id=source.pk,
        )
    Membership.objects.create(company=world[4], user=actor, role="admin")
    revision = current_revision(world[4])
    payload = dict(revision.payload)
    payload["modules"] = ["inventory"]
    publish_revision(
        actor, world[4].pk, create_draft(actor, world[4].pk, payload, revision.version).pk
    )
    foreign = save_warehouse(actor, world[4].pk, {"code": "FOREIGN", "name": "Foreign warehouse"})
    with pytest.raises(Http404):
        post(state, "transfer", destination_warehouse_id=foreign.pk)
    with pytest.raises(Http404):
        post_document(
            actor,
            world[4].pk,
            "issue",
            uuid.uuid4(),
            [{"item_id": str(item.pk), "quantity": "1"}],
            "Cross-company source",
            source_warehouse_id=source.pk,
        )
    assert not StockDocument.objects.exists()


def test_module_off_history_and_corrections_require_reactivation(world):
    state = stock(world)
    actor, company, item, source, destination, order, receipt, client = state
    issue, _ = post(state, "issue", "2")
    save_warehouse(
        actor,
        company.pk,
        {"code": source.code, "name": source.name, "is_active": False},
        source.pk,
        1,
    )
    revision = current_revision(company)
    payload = dict(revision.payload)
    payload["modules"] = []
    publish_revision(
        actor, company.pk, create_draft(actor, company.pk, payload, revision.version).pk
    )
    with pytest.raises(PermissionDenied):
        post(state)
    with pytest.raises(ValidationError, match="Reactivate"):
        reverse_document(actor, company.pk, issue.pk, 1, "Restore")
    save_warehouse(
        actor,
        company.pk,
        {"code": source.code, "name": source.name, "is_active": True},
        source.pk,
        2,
    )
    reverse_document(actor, company.pk, issue.pk, 1, "Restore after reactivation")
    assert balance(company.pk, source.pk, item.pk) == 2
    url = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/stock-documents/"
    assert client.get(url).json()["count"] == 1
    assert client.delete(url + str(issue.pk) + "/").status_code == 405


@pytest.mark.parametrize("mode", ["saas", "standalone"])
def test_api_post_search_paging_strict_input_and_readonly_admin(world, settings, mode):
    state = stock(world)
    actor, company, item, source, destination, order, receipt, client = state
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    settings.ERP_DEPLOYMENT_MODE = mode
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    body = {
        "kind": "transfer",
        "client_token": str(uuid.uuid4()),
        "reason": "Move to packing",
        "reference": "PACK-1",
        "source_warehouse_id": str(source.pk),
        "destination_warehouse_id": str(destination.pk),
        "lines": [{"item_id": str(item.pk), "quantity": "1"}],
    }
    posted = client.post(prefix + "stock-documents/", body, format="json")
    assert posted.status_code == 201, posted.data
    row = posted.json()
    assert len(row["entries"]) == 2
    assert client.post(prefix + "stock-documents/", body, format="json").status_code == 200
    assert client.get(prefix + "stock-documents/?search=PACK-1&kind=transfer").json()["count"] == 1
    assert client.get(prefix + "stock-documents/?page=-1").status_code == 400
    assert (
        client.post(
            prefix + "stock-documents/", {**body, "company_id": str(company.pk)}, format="json"
        ).status_code
        == 400
    )
    assert (
        client.post(
            prefix + f"stock-documents/{row['id']}/reverse/",
            {"version": 1, "note": "Wrong destination"},
            format="json",
        ).status_code
        == 200
    )
    movements = client.get(prefix + "stock-movements/").json()["results"]
    assert sum(Decimal(m["quantity"]) for m in movements) == 2
    assert any(m["stock_document_number"] == row["number"] for m in movements)
    admin = client.get(
        f"/admin/purchasing/stockdocument/{row['id']}/change/?tenant={company.tenant_id}"
    )
    assert admin.status_code == 200
    assert b'name="_save"' not in admin.content


def test_readers_and_foreign_company_grants_cannot_mutate_stock(world):
    state = stock(world)
    actor, company, item, source, destination, order, receipt, client = state
    role = CompanyRole.objects.create(
        company=company, name="Stock reader", permissions=["inventory.read"]
    )
    Membership.objects.filter(company=company, user=world[1]).update(custom_role=role)
    client.force_login(world[1])
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    assert client.get(prefix + "stock-documents/").status_code == 200
    assert (
        client.post(
            prefix + "stock-documents/",
            {
                "kind": "issue",
                "client_token": str(uuid.uuid4()),
                "reason": "No grant",
                "source_warehouse_id": str(source.pk),
                "lines": [{"item_id": str(item.pk), "quantity": "1"}],
            },
            format="json",
        ).status_code
        == 403
    )
    assert client.get(prefix + f"purchase-receipts/{receipt.pk}/return-source/").status_code == 403
    assert (
        client.post(
            prefix + f"stock-documents/{uuid.uuid4()}/reverse/", {}, format="json"
        ).status_code
        == 403
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["issue", "supplier_return"])
def test_parallel_stock_consumption_is_serialized(world, kind):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks required.")
    state = stock(world)
    actor, company, item, source, destination, order, receipt, client = state
    line_id = receipt.lines.get().pk
    barrier = Barrier(2)

    def consume(_):
        connections.close_all()
        try:
            user = User.objects.get(pk=actor.pk)
            barrier.wait(timeout=10)
            with tenant_scope(user, company.tenant_id):
                try:
                    values = {
                        "source_warehouse_id": source.pk,
                        "lines": [{"item_id": str(item.pk), "quantity": "2"}],
                    }
                    if kind == "supplier_return":
                        values = {
                            "receipt_id": receipt.pk,
                            "receipt_version": 1,
                            "lines": [{"receipt_line_id": str(line_id), "quantity": "2"}],
                        }
                    post_document(
                        user, company.pk, kind, uuid.uuid4(), reason="Concurrent", **values
                    )
                    return "posted"
                except RequisitionConflict:
                    return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(consume, [0, 1])) == ["conflict", "posted"]
    assert balance(company.pk, source.pk, item.pk) == 0
    assert StockDocument.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_parallel_transfer_reversal_has_one_balanced_effect(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks required.")
    state = stock(world)
    actor, company, item, source, destination, order, receipt, client = state
    doc, _ = post(state, "transfer", "2")
    barrier = Barrier(2)

    def reverse(_):
        connections.close_all()
        try:
            user = User.objects.get(pk=actor.pk)
            barrier.wait(timeout=10)
            with tenant_scope(user, company.tenant_id):
                try:
                    reverse_document(user, company.pk, doc.pk, 1, "Concurrent correction")
                    return "posted"
                except RequisitionConflict:
                    return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reverse, [0, 1])) == ["conflict", "posted"]
    assert balance(company.pk, source.pk, item.pk) == 2
    assert balance(company.pk, destination.pk, item.pk) == 0
    assert StockMovement.objects.count() == 5


@pytest.mark.django_db(transaction=True)
def test_stock_document_rls_and_composite_warehouse_sources(world, runtime_role):
    state = stock(world)
    actor, company, item, source, destination, order, receipt, client = state
    doc, _ = post(state, "supplier_return")
    tenant = Tenant.objects.create(name="Foreign stock tenant", slug="foreign-stock")
    TenantMembership.objects.create(tenant=tenant, user=actor)
    with runtime_role():
        with tenant_scope(actor, company.tenant_id):
            assert StockDocument.all_objects.count() == 1
            assert StockDocumentLine.all_objects.count() == 1
            with pytest.raises(IntegrityError), transaction.atomic():
                StockDocumentLine.objects.filter(document=doc).update(company=world[4])
            with pytest.raises(IntegrityError), transaction.atomic():
                StockMovement.objects.filter(document_line__document=doc).update(
                    warehouse=destination
                )
            with pytest.raises(IntegrityError), transaction.atomic():
                StockDocumentLine.objects.filter(document=doc).update(document_kind="issue")
        with _database_scope(None):
            assert (
                not StockDocument.all_objects.exists()
                and not StockDocumentLine.all_objects.exists()
            )
        with tenant_scope(actor, tenant.pk):
            assert (
                not StockDocument.all_objects.exists()
                and not StockDocumentLine.all_objects.exists()
            )
