from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from rest_framework.exceptions import PermissionDenied

from accounting.banking import import_statement, match_group
from accounting.models import JournalLine, ReceivableEntry
from accounting.receivables import collect_many, post, reverse
from accounting.services import LedgerConflict, period_for, set_period_state
from accounting.valuation import company_day
from foundation.tenancy import runtime_role_is_safe, tenant_scope
from masters.models import Partner
from masters.services import save_master

from .test_credit_settlement import destination
from .test_customer_returns import invoiced
from .test_receivables import prefix
from .test_valuation import net

pytestmark = pytest.mark.django_db


def three_invoices(world):
    actor, company, _, _, first, _, client, _, mappings = invoiced(world)
    second = destination(actor, company, first)
    third = destination(actor, company, first)
    return actor, company, [first, second, third], client, mappings


def allocation(invoices, amounts=("10", "5.5", "3")):
    amounts = amounts[: len(invoices)] if len(amounts) == 3 else amounts
    return [
        {"invoice_id": str(invoice.pk), "amount": amount}
        for invoice, amount in zip(invoices, amounts, strict=True)
    ]


def values(invoices, **changes):
    return {
        "client_token": uuid4(),
        "customer_id": invoices[0].fulfillment.order.customer_id,
        "reference": "dep-1",
        "allocations": allocation(invoices),
        **changes,
    }


def collections(company):
    return ReceivableEntry.objects.filter(company=company, kind="collection")


def outstanding(client, company, invoice):
    return client.get(prefix(company) + f"receivables/{invoice.pk}/").json()["outstanding"]


def test_one_payment_is_split_across_three_invoices(world):
    actor, company, invoices, client, mappings = three_invoices(world)
    root = prefix(company) + "receivables/"
    body = {
        "client_token": str(uuid4()),
        "customer_id": str(invoices[0].fulfillment.order.customer_id),
        "reference": "dep-1",
        "note": "Bank deposit",
        "allocations": allocation(invoices),
    }
    response = client.post(root + "collections/allocated/", body, format="json")
    assert response.status_code == 201, response.data
    data = response.json()
    assert data["total"] == "18.5000" and len(data["results"]) == 3
    assert [row["amount"] for row in data["results"]] == ["10.0000", "5.5000", "3.0000"]
    assert {row["reference"] for row in data["results"]} == {"DEP-1"}
    assert {row["allocation_token"] for row in data["results"]} == {body["client_token"]}
    assert collections(company).count() == 3
    assert [outstanding(client, company, row) for row in invoices] == [
        "14.6900",
        "6.8500",
        "9.3500",
    ]
    for row in data["results"]:
        entry = ReceivableEntry.objects.get(pk=row["id"])
        assert entry.journal.status == "posted"
        assert net(entry.journal, mappings["bank_account_id"]) == Decimal(row["amount"])
        assert net(entry.journal, mappings["receivable_account_id"]) == -Decimal(row["amount"])
    summary = client.get(root + "summary/").json()
    assert summary["total"] == summary["ledger_total"] == "30.8900"
    assert summary["difference"] == "0.0000"
    aging = client.get(root + "aging/", {"as_of": company_day(company)}).json()
    assert aging["totals"]["net"] == aging["ledger_total"] == "30.8900"
    assert aging["difference"] == "0.0000"


def test_invalid_allocations_create_nothing(world):
    actor, company, invoices, client, _ = three_invoices(world)
    other = save_master(
        Partner, actor, company.pk, {"code": "OTHER", "name": "Other buyer", "is_customer": True}
    )
    foreign = destination(actor, company, invoices[0], other.pk)
    before = ReceivableEntry.objects.count()

    def attempt(error, **changes):
        with pytest.raises(error):
            collect_many(actor, company.pk, **values(invoices, **changes))
        assert ReceivableEntry.objects.count() == before

    attempt(ValidationError, allocations=allocation([invoices[0], foreign], ("1", "1")))
    attempt(ValidationError, allocations=allocation([invoices[0], invoices[0]], ("1", "2")))
    attempt(ValidationError, allocations=allocation(invoices[:1], ("1",)))
    attempt(ValidationError, allocations=allocation(invoices * 17, ("1",) * 51))
    attempt(LedgerConflict, allocations=allocation(invoices[:2], ("1", "12.36")))
    attempt(ValidationError, allocations=allocation(invoices[:2], ("1", "0")))
    attempt(ValidationError, allocations=allocation(invoices[:2], ("1", "1.001")))
    attempt(ValidationError, allocations=allocation(invoices[:2], ("1", "-1")))
    attempt(ValidationError, customer_id=None)
    assert not collections(company).exists()

    root = prefix(company) + "receivables/collections/allocated/"
    body = {
        "client_token": str(uuid4()),
        "customer_id": str(invoices[0].fulfillment.order.customer_id),
        "reference": "API",
        "allocations": allocation(invoices[:2], ("1", "2")),
    }
    single = {**body, "allocations": body["allocations"][:1]}
    assert client.post(root, single, format="json").status_code == 400
    assert client.post(root, {**body, "extra": 1}, format="json").status_code == 400
    over = {**body, "allocations": allocation(invoices[:2], ("1", "99"))}
    assert client.post(root, over, format="json").status_code == 409
    client.force_login(world[1])
    assert client.post(root, body, format="json").status_code == 403
    with pytest.raises(PermissionDenied):
        collect_many(world[1], company.pk, **values(invoices))
    assert ReceivableEntry.objects.count() == before


def test_closed_period_rejects_the_whole_payment(world):
    actor, company, invoices, _, _ = three_invoices(world)
    before = ReceivableEntry.objects.count()
    period = period_for(company, company_day(company))
    set_period_state(actor, company.pk, period.pk, period.version, True, "Close for test")
    with pytest.raises((LedgerConflict, ValidationError)):
        collect_many(actor, company.pk, **values(invoices))
    assert ReceivableEntry.objects.count() == before


def test_replay_returns_stored_entries_and_conflicts_are_rejected(world):
    actor, company, invoices, client, _ = three_invoices(world)
    request = values(invoices)
    rows, created = collect_many(actor, company.pk, **request)
    assert created and len(rows) == 3
    reversal, _ = reverse(actor, company.pk, rows[0].pk, uuid4(), "Fix")
    assert reversal.allocation_token is None
    replay, created = collect_many(actor, company.pk, **request)
    assert not created and [row.pk for row in replay] == [row.pk for row in rows]
    shuffled = {**request, "allocations": list(reversed(request["allocations"]))}
    again, created = collect_many(actor, company.pk, **shuffled)
    assert not created and {row.pk for row in again} == {row.pk for row in rows}
    changed = {**request, "allocations": allocation(invoices, ("10", "5.5", "3.01"))}
    with pytest.raises(LedgerConflict):
        collect_many(actor, company.pk, **changed)
    with pytest.raises(LedgerConflict):
        collect_many(actor, company.pk, **{**request, "reference": "OTHER"})
    assert collections(company).count() == 4

    single, _ = post(
        actor, company.pk, "collection", invoices[0].pk, uuid4(), reference="PLAIN", amount="1"
    )
    with pytest.raises(LedgerConflict):
        collect_many(
            actor,
            company.pk,
            **values(invoices, client_token=single.client_token, reference="NEW"),
        )
    with pytest.raises(LedgerConflict):
        post(
            actor,
            company.pk,
            "collection",
            invoices[1].pk,
            request["client_token"],
            reference="OTHER-2",
            amount="1",
        )
    with pytest.raises(LedgerConflict):
        collect_many(actor, company.pk, **values(invoices[:2], reference="PLAIN"))
    root = prefix(company) + "receivables/collections/allocated/"
    api = {
        "client_token": str(request["client_token"]),
        "customer_id": str(request["customer_id"]),
        "reference": "dep-1",
        "allocations": request["allocations"],
    }
    assert client.post(root, api, format="json").status_code == 200


def test_one_allocated_collection_reverses_on_its_own(world):
    actor, company, invoices, client, _ = three_invoices(world)
    rows, _ = collect_many(actor, company.pk, **values(invoices))
    endpoint = prefix(company) + f"receivables/{rows[1].pk}/reverse/"
    body = {"client_token": str(uuid4()), "note": "Wrong"}
    response = client.post(endpoint, body, format="json")
    assert response.status_code == 201, response.data
    assert [outstanding(client, company, row) for row in invoices] == [
        "14.6900",
        "12.3500",
        "9.3500",
    ]
    assert ReceivableEntry.objects.filter(allocation_token=rows[0].allocation_token).count() == 3


@pytest.mark.django_db(transaction=True)
def test_postgres_runtime_role_can_allocate_a_payment(world, runtime_role):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL verification only.")
    actor, company, invoices, _, _ = three_invoices(world)
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        rows, created = collect_many(actor, company.pk, **values(invoices))
        assert created and len(rows) == 3
        assert runtime_role_is_safe()
    with tenant_scope(actor, company.tenant_id):
        assert collections(company).count() == 3
        with pytest.raises(LedgerConflict):
            collect_many(actor, company.pk, **values(invoices[:2], reference="DEP-1"))


def test_allocated_collections_match_one_bank_deposit(world):
    actor, company, invoices, client, mappings = three_invoices(world)
    rows, _ = collect_many(actor, company.pk, **values(invoices))
    today = company_day(company)
    statement, _ = import_statement(
        actor,
        company.pk,
        account_id=mappings["bank_account_id"],
        client_token=uuid4(),
        reference="Deposit statement",
        starts_on=today,
        ends_on=today,
        opening_balance="0",
        closing_balance="18.5",
        lines=[{"entry_date": today, "reference": "DEPOSIT", "amount": "18.5"}],
    )
    line = statement.lines.get()
    book = JournalLine.objects.filter(
        journal__in=[row.journal for row in rows], account_id=mappings["bank_account_id"]
    )
    assert book.count() == 3
    match_group(
        actor,
        company.pk,
        statement.pk,
        line.pk,
        expected_version=line.version,
        journal_line_ids=[row.pk for row in book],
    )
    line.refresh_from_db()
    assert line.group_matches.count() == 3
