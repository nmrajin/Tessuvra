from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, connections, transaction

from accounting.models import ReceivableEntry, ReceivableSetup
from accounting.receivables import ACCOUNT_KINDS, configure, post, reverse
from accounting.services import LedgerConflict, ledger_for, save_account
from accounting.settlements import write_journal
from accounting.valuation import company_day
from foundation.tenancy import _database_scope, tenant_scope
from sales.services import fulfill

from .test_sales_fulfillment import request_values, sales_state
from .test_valuation import net

pytestmark = pytest.mark.django_db


def prepared(world, *, stock=True):
    actor, company, _, warehouse, order, client, _ = sales_state(world, stock=stock)
    delivery, _ = fulfill(
        actor, company.pk, order.pk, **request_values(order, warehouse if stock else None)
    )
    accounts = {}
    for key, kind in ACCOUNT_KINDS.items():
        accounts[f"{key}_id"] = save_account(
            actor,
            company.pk,
            {"code": key.upper(), "name": key, "kind": kind, "is_active": True},
        ).pk
    setup, _ = configure(actor, company.pk, accounts)
    return actor, company, delivery, setup, client


def prefix(company):
    return f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"


def test_customer_invoice_and_collection_corrections_restore_the_balance(world):
    actor, company, delivery, setup, client = prepared(world)
    base = prefix(company)
    endpoint = base + "receivables/"
    source = endpoint + f"fulfillments/{delivery.pk}/"
    assert client.get(endpoint + "fulfillments/").json()["count"] == 1
    preview = client.get(source).json()
    assert preview["amount"] == "40.0000"
    assert {line["item"] for line in preview["lines"]} == {"PAPER", "LABOR"}
    values = {"client_token": str(uuid4()), "due_date": str(company_day(company))}
    bad = client.post(source, {**values, "amount": "0.05"}, format="json")
    assert bad.status_code == 400
    response = client.post(source, values, format="json")
    assert response.status_code == 201, response.data
    invoice = response.json()
    assert invoice["reference"].startswith("CI-") and invoice["outstanding"] == "40.0000"
    assert client.post(source, values, format="json").status_code == 200
    assert (
        client.post(source, {**values, "client_token": str(uuid4())}, format="json").status_code
        == 409
    )
    assert client.get(endpoint + "fulfillments/").json()["count"] == 0
    assert net(
        ReceivableEntry.objects.get(pk=invoice["id"]).journal, setup.revenue_account_id
    ) == Decimal("-40")
    fulfillment_reversal = (
        base + f"sales-orders/{delivery.order_id}/fulfillments/{delivery.pk}/reverse/"
    )
    assert (
        client.post(fulfillment_reversal, {"reason": "Mistake"}, format="json").status_code == 409
    )

    collection_path = endpoint + f"{invoice['id']}/collections/"
    collection_values = {"client_token": str(uuid4()), "amount": "15", "reference": "Bank-123"}
    paid = client.post(collection_path, collection_values, format="json")
    assert paid.status_code == 201, paid.data
    assert client.post(collection_path, collection_values, format="json").status_code == 200
    overpaid = {"client_token": str(uuid4()), "amount": "26", "reference": "BANK-OTHER"}
    assert client.post(collection_path, overpaid, format="json").status_code == 409
    assert (
        client.get(endpoint, {"open_only": True}).json()["results"][0]["outstanding"] == "25.0000"
    )
    report = client.get(endpoint + "summary/").json()
    assert report["total"] == report["ledger_total"] == "25.0000"
    assert report["difference"] == "0.0000"
    correction = {"client_token": str(uuid4()), "note": "Payment was entered in error"}
    invoice_reverse = endpoint + f"{invoice['id']}/reverse/"
    assert client.post(invoice_reverse, correction, format="json").status_code == 409
    collected = paid.json()
    collection_reverse = endpoint + f"{collected['id']}/reverse/"
    assert client.post(collection_reverse, correction, format="json").status_code == 201
    assert client.post(collection_reverse, correction, format="json").status_code == 200
    assert client.get(endpoint + f"{invoice['id']}/").json()["outstanding"] == "40.0000"
    correct_invoice = {"client_token": str(uuid4()), "note": "Delivery entered in error"}
    assert client.post(invoice_reverse, correct_invoice, format="json").status_code == 201
    assert (
        client.post(fulfillment_reversal, {"reason": "Mistake"}, format="json").status_code == 200
    )
    assert client.get(endpoint + "summary/").json()["total"] == "0.0000"


def test_receivables_reports_and_config_are_company_scoped(world):
    actor, company, delivery, setup, client = prepared(world, stock=False)
    assert ReceivableSetup.objects.count() == 1
    wrong_account = {
        "receivable_account_id": setup.bank_account_id,
        "revenue_account_id": setup.revenue_account_id,
        "bank_account_id": setup.receivable_account_id,
    }
    with pytest.raises(LedgerConflict):
        configure(actor, company.pk, wrong_account)
    endpoint = prefix(company) + "receivables/"
    other_company = world[4]
    client.force_login(world[2])
    foreign = prefix(other_company) + f"receivables/fulfillments/{delivery.pk}/"
    assert client.get(foreign).status_code == 404
    assert client.get(endpoint + "aging/", {"as_of": company_day(company)}).status_code == 404
    client.force_login(world[1])
    assert client.get(endpoint).status_code == 403
    assert client.get(endpoint + "summary/").status_code == 403
    assert client.get(endpoint + "aging/", {"as_of": company_day(company)}).status_code == 403


def test_customer_aging_uses_posting_dates_and_preserves_reversed_history(world, monkeypatch):
    actor, company, delivery, _, client = prepared(world, stock=False)
    today = company_day(company)
    invoice, _ = post(actor, company.pk, "invoice", delivery.pk, uuid4(), due_date=today)
    posting_date = today + timedelta(days=2)
    monkeypatch.setattr("accounting.receivables.company_day", lambda company: posting_date)
    collection, _ = post(
        actor, company.pk, "collection", invoice.pk, uuid4(), reference="BANK-AGING", amount="5"
    )
    posting_date += timedelta(days=1)
    reverse(actor, company.pk, collection.pk, uuid4(), "Duplicate collection")
    posting_date += timedelta(days=1)
    reverse(actor, company.pk, invoice.pk, uuid4(), "Duplicate invoice")
    path = prefix(company) + "receivables/aging/"

    assert client.get(path, {"as_of": "wrong"}).status_code == 400
    for offset, expected, bucket in [
        (-1, "0.0000", "current"),
        (0, "20.0000", "current"),
        (1, "20.0000", "overdue_1_30"),
        (2, "15.0000", "overdue_1_30"),
        (3, "20.0000", "overdue_1_30"),
        (4, "0.0000", "overdue_1_30"),
    ]:
        response = client.get(path, {"as_of": today + timedelta(days=offset)})
        assert response.status_code == 200, response.data
        report = response.json()
        assert report["totals"][bucket] == report["totals"]["net"] == expected
        assert report["ledger_total"] == expected and report["difference"] == "0.0000"
        if report["results"]:
            (row,) = report["results"]
            assert row["customer_id"] == str(delivery.order.customer_id)
            assert row["customer_code"] == "CUST" and row["customer_name"] == "Customer"
            assert row[bucket] == expected
        assert report["count"] == int(expected != "0.0000")


def test_customer_aging_uses_inclusive_overdue_boundaries(world):
    actor, company, delivery, _, client = prepared(world, stock=False)
    today = company_day(company)
    post(actor, company.pk, "invoice", delivery.pk, uuid4(), due_date=today)
    path = prefix(company) + "receivables/aging/"
    for days, bucket in [
        (30, "overdue_1_30"),
        (31, "overdue_31_60"),
        (60, "overdue_31_60"),
        (61, "overdue_61_90"),
        (90, "overdue_61_90"),
        (91, "overdue_91_plus"),
    ]:
        response = client.get(path, {"as_of": today + timedelta(days=days)})
        assert response.status_code == 200, response.data
        totals = response.json()["totals"]
        assert {key for key, value in totals.items() if value != "0.0000"} == {bucket, "net"}
        assert totals[bucket] == totals["net"] == "20.0000"


@pytest.mark.django_db(transaction=True)
def test_postgres_receivable_guards_reject_wrong_journal_and_hide_rows(world, runtime_role):
    actor, company, delivery, setup, _ = prepared(world, stock=False)
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        today = company_day(company)
        ledger = ledger_for(company)
        row = ReceivableEntry(
            company=company,
            setup=setup,
            fulfillment=delivery,
            kind="invoice",
            reference="CI-BAD-JOURNAL",
            amount=Decimal("20"),
            due_date=today,
            client_token=uuid4(),
            creation_hash="fixture",
            created_by=actor,
        )
        with (
            pytest.raises(IntegrityError, match="Customer journal does not match"),
            transaction.atomic(),
        ):
            write_journal(
                actor,
                company,
                ledger,
                today,
                row,
                origin="receivable",
                description="Incorrect debit",
                source=None,
                signed=[
                    (setup.bank_account_id, Decimal("20")),
                    (setup.revenue_account_id, Decimal("-20")),
                ],
            )
        invoice, _ = post(actor, company.pk, "invoice", delivery.pk, uuid4(), due_date=today)
        with pytest.raises(IntegrityError), transaction.atomic():
            ReceivableEntry.objects.filter(pk=invoice.pk).update(amount=Decimal("10"))
        with _database_scope(None):
            assert (
                not ReceivableEntry.all_objects.exists()
                and not ReceivableSetup.all_objects.exists()
            )


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_collections_cannot_overpay(world):
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent customer collections require PostgreSQL.")
    actor, company, delivery, _, _ = prepared(world, stock=False)
    invoice, _ = post(
        actor, company.pk, "invoice", delivery.pk, uuid4(), due_date=company_day(company)
    )
    barrier = Barrier(2)

    def collect(index):
        try:
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                post(
                    actor,
                    company.pk,
                    "collection",
                    invoice.pk,
                    uuid4(),
                    reference=f"BANK-{index}",
                    amount="15",
                )
            return True
        except LedgerConflict:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(collect, range(2))) == [False, True]
