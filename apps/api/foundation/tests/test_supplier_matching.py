import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from django.db import IntegrityError, connection, connections, transaction

from accounting import payables
from accounting.models import PayableEntry, PayableMatch
from accounting.payables import post_matched_bill, reverse
from accounting.services import LedgerConflict
from accounting.valuation import company_day
from foundation.tenancy import _database_scope, tenant_scope
from masters.models import Item
from masters.services import save_master
from purchasing.fulfillment import post_receipt, reverse_receipt

from .test_fulfillment import quantities
from .test_payables import command, supplier_setup
from .test_valuation import another_order, receive, return_stock

pytestmark = pytest.mark.django_db


def prefix_for(company):
    return f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/payables/"


def allocation(receipt, quantity):
    return {"receipt_line_id": str(receipt.lines.get().pk), "quantity": quantity}


def matched_bill(state, reference, amount, lines):
    owner, company, *_ = state
    return post_matched_bill(
        owner, company.pk, uuid.uuid4(), reference, amount, company_day(company), lines
    )[0]


def second_receipt(world, state, quantity):
    order = another_order(world, state, "12.3456")
    return receive((*state[:4], order, *state[5:]), quantity)


def test_match_multiple_receipts_then_bill_remainder_with_exact_rounding(world):
    state, _ = supplier_setup(world)
    owner, company, _, _, order, client, _, _ = state
    first = receive(state, "2")
    second = second_receipt(world, state, "1")
    prefix = prefix_for(company)
    body = {
        "client_token": str(uuid.uuid4()),
        "reference": "first-invoice",
        "amount": "24.70",
        "due_date": str(company_day(company)),
        "lines": [allocation(first, "1"), allocation(second, "1")],
    }
    assert client.post(prefix + "matched-bills/", body, format="json").status_code == 201
    replay = client.post(
        prefix + "matched-bills/", {**body, "lines": body["lines"][::-1]}, format="json"
    )
    assert replay.status_code == 200, replay.data
    bill = PayableEntry.objects.get(pk=replay.data["id"])
    detail = client.get(prefix + f"{bill.pk}/")
    assert detail.status_code == 200, detail.data
    assert {row["receipt_id"]: row["accrual"] for row in detail.data["matches"]} == {
        str(first.pk): "12.3500",
        str(second.pk): "12.3500",
    }
    assert bill.accrual == Decimal("24.70")
    assert (
        client.get(prefix + f"receipts/{first.pk}/").data["lines"][0]["remaining_quantity"]
        == "1.000000"
    )
    listing = client.get(prefix + f"receipts/?supplier_id={order.supplier_id}")
    assert listing.status_code == 200, listing.data
    assert [row["id"] for row in listing.data["results"]] == [str(first.pk)]
    with pytest.raises(LedgerConflict, match="without a supplier bill"):
        command(state, "bill", first, "24.69", "WHOLE")
    with pytest.raises(LedgerConflict, match="unbilled"):
        matched_bill(state, "TOO-MUCH", "24.69", [allocation(first, "2")])
    with pytest.raises(LedgerConflict):
        return_stock(state, first)
    final = matched_bill(state, "REMAINDER", "12.34", [allocation(first, "1")])
    assert final.accrual == Decimal("12.34")
    assert client.get(prefix + "receipts/").data["count"] == 0
    assert client.get(prefix + "summary/").data["difference"] == "0.0000"
    with pytest.raises(LedgerConflict, match="later matched"):
        reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Correct the invoice")
    reverse(owner, company.pk, final.pk, uuid.uuid4(), "Correct the remainder")
    reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Correct the invoice")
    assert client.get(prefix + "receipts/").data["count"] == 2
    assert client.get(prefix + "summary/").data["total"] == "0.0000"


def test_full_secondary_receipt_return_and_settlement(world):
    state, _ = supplier_setup(world)
    owner, company, _, _, order, client, _, _ = state
    first = receive(state, "2")
    second = second_receipt(world, state, "2")
    bill = matched_bill(
        state, "COMBINED", "49.38", [allocation(first, "2"), allocation(second, "2")]
    )
    secondary = second if bill.receipt_id == first.pk else first
    secondary.order.refresh_from_db()
    with pytest.raises(LedgerConflict, match="linked supplier accounting"):
        reverse_receipt(
            owner,
            company.pk,
            secondary.pk,
            secondary.version,
            secondary.order.version,
            "Wrong receipt",
        )
    returned = return_stock(state, secondary)
    prefix = prefix_for(company)
    listed = client.get(prefix + f"{bill.pk}/pending-credits/")
    assert listed.status_code == 200, listed.data
    assert [row["id"] for row in listed.data["results"]] == [str(returned.pk)]
    with pytest.raises(LedgerConflict, match="before paying"):
        command(state, "payment", bill, "1", "BANK")
    credit, _ = command(state, "credit", returned, "12.35", "CREDIT")
    assert (credit.receipt_id, credit.bill_id) == (secondary.pk, bill.pk)
    command(state, "payment", bill, "37.03", "BANK")
    assert client.get(prefix + "summary/").data["difference"] == "0.0000"


def test_acceptance_costs_are_split_between_stock_and_services(world):
    state, _ = supplier_setup(world)
    owner, company, item, _, _, client, _, _ = state
    stock = receive(state, "2")
    service = save_master(
        Item,
        owner,
        company.pk,
        {
            "code": "INSTALL",
            "name": "Installation",
            "kind": "service",
            "base_unit_id": item.base_unit_id,
        },
    )
    order = another_order(world, (*state[:2], service, *state[3:]), "12.3456")
    accepted, _ = post_receipt(
        owner, company.pk, order.pk, order.version, uuid.uuid4(), None, quantities(order, "2")
    )
    bill = matched_bill(
        state, "MIXED", "24.69", [allocation(stock, "1"), allocation(accepted, "1")]
    )
    assert (bill.accrual, bill.service_cost) == (Decimal("12.35"), Decimal("12.35"))
    final = matched_bill(state, "SERVICE-REST", "12.34", [allocation(accepted, "1")])
    assert (final.accrual, final.service_cost) == (0, Decimal("12.34"))
    assert client.get(prefix_for(company) + "summary/").data["difference"] == "0.0000"


@pytest.mark.django_db(transaction=True)
def test_postgres_supplier_match_scope_and_immutability(world, runtime_role, monkeypatch):
    state, _ = supplier_setup(world)
    owner, company, *_ = state
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        receipt = receive(state, "2")
        bill = matched_bill(state, "SPLIT", "12.35", [allocation(receipt, "1")])
        line = bill.matches.get()
        with _database_scope(None):
            assert not PayableMatch.all_objects.exists()
        assert PayableMatch.all_objects.filter(pk=line.pk).exists()
        with pytest.raises(IntegrityError), transaction.atomic():
            PayableMatch.all_objects.filter(pk=line.pk).update(quantity=Decimal("2"))
        with pytest.raises(IntegrityError), transaction.atomic():
            PayableMatch.all_objects.filter(pk=line.pk).delete()
        monkeypatch.setattr(payables, "cumulative_share", lambda *args: Decimal(0))
        with pytest.raises(IntegrityError, match="receipt cost allocation"), transaction.atomic():
            matched_bill(state, "WRONG-COST", "12.34", [allocation(receipt, "1")])
        assert PayableMatch.objects.count() == 1
        assert PayableEntry.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_matched_bills_cannot_overallocate(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL company locks")
    state, _ = supplier_setup(world)
    owner, company, *_ = state
    receipt = receive(state, "2")
    lines = [allocation(receipt, "2")]
    gate = Barrier(2)

    def post_invoice(reference):
        try:
            with tenant_scope(owner, company.tenant_id):
                gate.wait(timeout=10)
                matched_bill(state, reference, "24.69", lines)
                return "posted"
        except LedgerConflict:
            return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(post_invoice, ["FIRST", "SECOND"])) == ["conflict", "posted"]
    assert PayableMatch.objects.get().quantity == 2
