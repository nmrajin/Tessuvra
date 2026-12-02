"""Customer and supplier account statements: movements per partner that close on the aging net."""

import uuid
from datetime import timedelta

import pytest
from django.db import connection

from accounting import payables, receivables
from accounting.payables import post_service_credit
from accounting.payables import reverse as reverse_payable
from accounting.receivables import post, post_return
from accounting.receivables import post_service_credit as customer_credit
from accounting.receivables import reverse as reverse_receivable
from accounting.receivables import settle_credit as settle_customer_credit
from accounting.valuation import company_day
from foundation.models import AuditEvent
from foundation.tenancy import tenant_scope
from masters.models import Partner
from masters.services import save_master

from .test_credit_settlement import destination
from .test_customer_returns import invoiced, payload
from .test_payables import command, supplier_setup
from .test_receivables import prefix, prepared
from .test_report_exports import INJECTION, assert_export_grants, disable_modules, parse
from .test_service_credits import account as customer_account
from .test_supplier_credit_settlement import settle
from .test_supplier_matching import prefix_for
from .test_supplier_opening import opening_values, post_opening_api
from .test_valuation import receive, return_stock

pytestmark = pytest.mark.django_db
ZERO = "0.0000"


def aging_net(client, root, key, code, day):
    report = client.get(root + "aging/", {"as_of": day}).json()
    assert report["difference"] == ZERO
    row = next((item for item in report["results"] if item[key] == code), None)
    return row["net"] if row else ZERO


def statement(client, root, key, partner, day_from, day_to):
    response = client.get(root + "statement/", {key: partner, "from": day_from, "to": day_to})
    assert response.status_code == 200, response.content
    return response.json()


def shape(report):
    return [
        (line["date"], line["kind"], line["increase"], line["decrease"], line["balance"])
        for line in report["lines"]
    ]


def customer_history(world, monkeypatch):
    """Invoice, partial and full collections, a service credit, a return credit, a refund,
    a credit application and reversals on consecutive days."""
    actor, company, _, _, invoice, line, client, _, _ = invoiced(world)
    target = destination(actor, company, invoice)
    day = company_day(company)
    when = {"date": day}
    monkeypatch.setattr(receivables, "company_day", lambda company: when["date"])

    def at(offset):
        when["date"] = day + timedelta(days=offset)

    def collect(amount, reference):
        return post(
            actor,
            company.pk,
            "collection",
            invoice.pk,
            uuid.uuid4(),
            reference=reference,
            amount=amount,
        )[0]

    at(1)
    collect("10", "BANK-1")
    at(2)
    allowance = customer_account(actor, company, "ALLOW-ST", "income")
    service, _ = customer_credit(
        actor,
        company.pk,
        invoice.pk,
        uuid.uuid4(),
        amount="4",
        account_id=allowance.pk,
        note="Price allowance",
    )
    at(3)
    collect("10.69", "BANK-2")
    at(4)
    returned, _ = post_return(actor, company.pk, invoice.pk, **payload(line))
    at(5)
    transfer, _ = settle_customer_credit(
        actor,
        company.pk,
        "apply_credit",
        invoice.pk,
        uuid.uuid4(),
        amount="7.25",
        target_id=target.pk,
    )
    refund, _ = settle_customer_credit(
        actor,
        company.pk,
        "refund",
        invoice.pk,
        uuid.uuid4(),
        amount="5.1",
        reference="REF-1",
    )
    at(6)
    reverse_receivable(actor, company.pk, refund.pk, uuid.uuid4(), "Refund bounced")
    at(7)
    reverse_receivable(actor, company.pk, transfer.pk, uuid.uuid4(), "Applied in error")
    at(8)
    reverse_receivable(actor, company.pk, returned.pk, uuid.uuid4(), "Return cancelled")
    return (
        actor,
        company,
        invoice,
        target,
        client,
        day,
        {
            "service": service,
            "returned": returned,
            "transfer": transfer,
            "refund": refund,
        },
    )


def test_customer_statement_lists_every_movement_and_closes_on_the_aging_net(world, monkeypatch):
    actor, company, invoice, target, client, day, rows = customer_history(world, monkeypatch)
    root = prefix(company) + "receivables/"
    customer = str(invoice.fulfillment.order.customer_id)
    full = statement(client, root, "customer_id", customer, day, day + timedelta(days=8))
    assert full["partner"] == {"id": customer, "code": "CUST", "name": "Customer"}
    assert full["currency"] and full["decimal_places"] == 2
    assert full["from"] == str(day) and full["to"] == str(day + timedelta(days=8))
    assert full["opening_balance"] == ZERO
    d = lambda n: str(day + timedelta(days=n))  # noqa: E731
    assert shape(full) == [
        (d(0), "Customer invoice", "24.6900", ZERO, "24.6900"),
        (d(0), "Customer invoice", "12.3500", ZERO, "37.0400"),
        (d(1), "Customer collection", ZERO, "10.0000", "27.0400"),
        (d(2), "Customer service credit", ZERO, "4.0000", "23.0400"),
        (d(3), "Customer collection", ZERO, "10.6900", "12.3500"),
        (d(4), "Customer credit note", ZERO, "12.3500", ZERO),
        (d(5), "Customer refund", "5.1000", ZERO, "5.1000"),
        (d(6), "Reversal: Customer refund", ZERO, "5.1000", ZERO),
        (d(8), "Reversal: Customer credit note", "12.3500", ZERO, "12.3500"),
    ]
    assert full["closing_balance"] == "12.3500"
    # Credit applications net to zero for the customer, so neither leg is listed.
    listed = {line["entry_id"] for line in full["lines"]}
    assert str(rows["transfer"].pk) not in listed
    assert str(rows["transfer"].reversal.pk) not in listed
    by_id = {line["entry_id"]: line for line in full["lines"]}
    service = by_id[str(rows["service"].pk)]
    assert service["reference"] == rows["service"].reference
    assert service["applies_to"] == invoice.reference
    assert by_id[str(rows["refund"].pk)]["applies_to"] == invoice.reference
    due = [line["due_date"] for line in full["lines"] if line["kind"] == "Customer invoice"]
    assert due == [str(day), str(day)]

    for offset in range(-1, 11):
        to = day + timedelta(days=offset)
        report = statement(client, root, "customer_id", customer, day - timedelta(days=2), to)
        assert report["closing_balance"] == aging_net(client, root, "customer_id", customer, to), (
            offset
        )
        assert report["opening_balance"] == ZERO
    # A later start carries earlier postings into the opening balance.
    later = statement(client, root, "customer_id", customer, day + timedelta(days=3), d(8))
    assert later["opening_balance"] == "23.0400"
    assert shape(later)[0] == (d(3), "Customer collection", ZERO, "10.6900", "12.3500")
    assert later["closing_balance"] == full["closing_balance"]
    after = statement(client, root, "customer_id", customer, day + timedelta(days=9), d(10))
    assert (
        after["lines"] == [] and after["opening_balance"] == after["closing_balance"] == "12.3500"
    )
    # The other invoice's customer credit is part of the same customer's balance, not another's.
    assert target.fulfillment.order.customer_id == invoice.fulfillment.order.customer_id


def supplier_history(world, monkeypatch):
    state, setup = supplier_setup(world)
    owner, company, _, _, order, client, _, _ = state
    values = opening_values(state)
    posted = post_opening_api(client, prefix_for(company) + "opening/", values)
    assert posted.status_code == 201, posted.data
    receipt = receive(state, "2")
    bill, _ = command(state, "bill", receipt, "20", "BILL-ST")
    day = company_day(company)
    when = {"date": day}
    monkeypatch.setattr(payables, "company_day", lambda company: when["date"])

    def at(offset):
        when["date"] = day + timedelta(days=offset)

    at(1)
    first, _ = command(state, "payment", bill, "8", "PAY-1")
    at(2)
    allowance = customer_account(owner, company, "ALLOW-SUP", "income")
    service, _ = post_service_credit(
        owner,
        company.pk,
        bill.pk,
        uuid.uuid4(),
        reference="SC-ST",
        amount="2",
        account_id=allowance.pk,
        note="Allowance",
    )
    at(3)
    command(state, "payment", bill, "10", "PAY-2")
    at(4)
    returned = return_stock(state, receipt)
    credit, _ = command(state, "credit", returned, "12.35", "RC-ST")
    at(5)
    refund = settle(state, bill, "refund", "7.35", reference="REF-ST")
    at(6)
    reverse_payable(owner, company.pk, refund.pk, uuid.uuid4(), "Refund bounced")
    at(7)
    reverse_payable(owner, company.pk, first.pk, uuid.uuid4(), "Payment bounced")
    return state, client, company, order.supplier, day, bill, service, refund


def test_supplier_statement_lists_every_movement_and_closes_on_the_aging_net(world, monkeypatch):
    state, client, company, supplier, day, bill, service, refund = supplier_history(
        world, monkeypatch
    )
    root = prefix_for(company)
    key = str(supplier.pk)
    d = lambda n: str(day + timedelta(days=n))  # noqa: E731
    full = statement(client, root, "supplier_id", key, day - timedelta(days=3), d(7))
    assert full["partner"]["code"] == supplier.code and full["opening_balance"] == ZERO
    assert shape(full) == [
        (d(-1), "Supplier bill", "25.5000", ZERO, "25.5000"),
        (d(0), "Supplier bill", "20.0000", ZERO, "45.5000"),
        (d(1), "Supplier payment", ZERO, "8.0000", "37.5000"),
        (d(2), "Supplier service credit", ZERO, "2.0000", "35.5000"),
        (d(3), "Supplier payment", ZERO, "10.0000", "25.5000"),
        (d(4), "Supplier credit note", ZERO, "12.3500", "13.1500"),
        (d(5), "Supplier refund", "7.3500", ZERO, "20.5000"),
        (d(6), "Reversal: Supplier refund", ZERO, "7.3500", "13.1500"),
        (d(7), "Reversal: Supplier payment", "8.0000", ZERO, "21.1500"),
    ]
    assert full["closing_balance"] == "21.1500"
    by_id = {line["entry_id"]: line for line in full["lines"]}
    assert by_id[str(service.pk)]["applies_to"] == bill.reference
    assert by_id[str(service.pk)]["reference"] == "SC-ST"
    opening_bill = next(line for line in full["lines"] if line["date"] == d(-1))
    assert opening_bill["due_date"] == str(day - timedelta(days=35))
    for offset in range(-2, 9):
        to = day + timedelta(days=offset)
        report = statement(client, root, "supplier_id", key, day - timedelta(days=3), to)
        assert report["closing_balance"] == aging_net(client, root, "supplier_id", key, to), offset
    # Opening balance is everything posted before the start date, including the opening invoice.
    later = statement(client, root, "supplier_id", key, day, d(7))
    assert later["opening_balance"] == "25.5000" and later["lines"][0]["balance"] == "45.5000"
    assert later["closing_balance"] == full["closing_balance"]


def test_statement_csv_has_opening_lines_closing_escaping_filename_and_audit(world, monkeypatch):
    actor, company, invoice, _, client, day, rows = customer_history(world, monkeypatch)
    customer = invoice.fulfillment.order.customer
    Partner.objects.filter(pk=customer.pk).update(name=INJECTION)
    root = prefix(company) + "receivables/"
    params = {
        "customer_id": str(customer.pk),
        "from": day + timedelta(days=2),
        "to": day + timedelta(days=8),
    }
    report = client.get(root + "statement/", params).json()
    response = client.get(root + "statement/export/", params)
    parsed = parse(response)
    assert response["Content-Disposition"] == (
        f'attachment; filename="tessuvra-customer-statement-CUST-{params["to"]}.csv"'
    )
    opening, *lines, closing = parsed
    assert opening["Document"] == "Opening balance" and opening["Date"] == str(params["from"])
    assert opening["Balance"] == report["opening_balance"] == "27.0400"
    assert closing["Document"] == "Closing balance" and closing["Date"] == str(params["to"])
    assert closing["Balance"] == report["closing_balance"] == "12.3500"
    assert [
        (
            row["Date"],
            row["Document"],
            row["Reference"],
            row["Applies to"],
            row["Increase"],
            row["Decrease"],
            row["Balance"],
        )
        for row in lines
    ] == [
        (
            line["date"],
            line["kind"],
            line["reference"],
            line["applies_to"],
            line["increase"],
            line["decrease"],
            line["balance"],
        )
        for line in report["lines"]
    ]
    assert {row["Customer name"] for row in parsed} == {"'" + INJECTION}
    assert {row["Customer code"] for row in parsed} == {"CUST"}
    (event,) = AuditEvent.objects.filter(company=company, action="accounting.report_exported")
    assert event.metadata == {
        "report": "customer_statement",
        "customer_id": str(customer.pk),
        "date_from": str(params["from"]),
        "date_to": str(params["to"]),
        "rows": len(lines),
    }
    reads = ["finance.read", "receivables.read"]
    assert_export_grants(
        world,
        actor,
        company,
        client,
        [(root + "statement/export/", params, reads, "finance.export")],
    )


def test_supplier_statement_csv_and_grants(world, monkeypatch):
    state, client, company, supplier, day, *_ = supplier_history(world, monkeypatch)
    owner = state[0]
    root = prefix_for(company)
    params = {"supplier_id": str(supplier.pk), "from": day, "to": day + timedelta(days=7)}
    response = client.get(root + "statement/export/", params)
    opening, *lines, closing = parse(response)
    assert response["Content-Disposition"] == (
        f'attachment; filename="tessuvra-supplier-statement-{supplier.code}-{params["to"]}.csv"'
    )
    assert opening["Balance"] == "25.5000" and closing["Balance"] == "21.1500"
    assert len(lines) == 8 and lines[0]["Document"] == "Supplier bill"
    (event,) = AuditEvent.objects.filter(company=company, action="accounting.report_exported")
    assert event.metadata["report"] == "supplier_statement" and event.metadata["rows"] == 8
    reads = ["finance.read", "payables.read"]
    assert_export_grants(
        world,
        owner,
        company,
        client,
        [(root + "statement/export/", params, reads, "finance.export")],
    )
    disable_modules(owner, company)
    assert client.get(root + "statement/", params).status_code == 200
    assert client.get(root + "statement/export/", params).status_code == 200


def test_statement_validation_roles_scope_and_line_limit(world, monkeypatch):
    actor, company, delivery, setup, client = prepared(world, stock=False)
    day = company_day(company)
    post(actor, company.pk, "invoice", delivery.pk, uuid.uuid4(), due_date=day)
    root = prefix(company) + "receivables/"
    customer = str(delivery.order.customer_id)
    good = {"customer_id": customer, "from": day, "to": day}
    assert client.get(root + "statement/", good).status_code == 200
    for missing in ("customer_id", "from", "to"):
        params = {key: value for key, value in good.items() if key != missing}
        assert client.get(root + "statement/", params).status_code == 400, missing
        assert client.get(root + "statement/export/", params).status_code == 400, missing
    backwards = client.get(root + "statement/", {**good, "from": day + timedelta(days=1)})
    assert backwards.status_code == 400
    assert client.get(root + "statement/", {**good, "from": "wrong"}).status_code == 400
    assert client.get(root + "statement/", {**good, "extra": "1"}).status_code == 400
    # A supplier-only partner, an unknown id and another company's partner are all 404.
    supplier_only = save_master(
        Partner,
        actor,
        company.pk,
        {"code": "SUPONLY", "name": "Supplier only", "is_customer": False, "is_supplier": True},
    )
    for other in (supplier_only.pk, uuid.uuid4()):
        assert client.get(root + "statement/", {**good, "customer_id": other}).status_code == 404
    foreign = save_master(
        Partner,
        world[2],
        world[4].pk,
        {"code": "FOREIGN", "name": "Foreign", "is_customer": True, "is_supplier": False},
    )
    assert client.get(root + "statement/", {**good, "customer_id": foreign.pk}).status_code == 404
    client.force_login(world[1])
    assert client.get(root + "statement/", good).status_code == 403
    client.force_login(world[2])
    assert client.get(root + "statement/", good).status_code == 404
    client.force_login(actor)
    monkeypatch.setattr("accounting.statements.MAX_STATEMENT_LINES", 0)
    limited = client.get(root + "statement/", good)
    assert limited.status_code == 400 and "Narrow the dates" in str(limited.json())
    assert client.get(root + "statement/export/", good).status_code == 400


def test_supplier_statement_rejects_customer_only_partners_and_bad_ranges(world):
    state, _ = supplier_setup(world)
    owner, company, _, _, order, client, *_ = state
    day = company_day(company)
    root = prefix_for(company)
    good = {"supplier_id": str(order.supplier.pk), "from": day, "to": day}
    assert client.get(root + "statement/", good).status_code == 200
    customer_only = save_master(
        Partner,
        owner,
        company.pk,
        {"code": "CUSTONLY", "name": "Customer only", "is_customer": True, "is_supplier": False},
    )
    assert (
        client.get(root + "statement/", {**good, "supplier_id": customer_only.pk}).status_code
        == 404
    )
    assert (
        client.get(root + "statement/", {**good, "from": day + timedelta(days=1)}).status_code
        == 400
    )
    assert client.get(root + "statement/", {**good, "supplier_id": uuid.uuid4()}).status_code == 404


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("side", ["customer", "supplier"])
def test_postgres_runtime_role_reads_statements_and_exports(world, runtime_role, side):
    if connection.vendor != "postgresql":
        pytest.skip("Restricted runtime role needs PostgreSQL.")
    if side == "customer":
        actor, company, delivery, _, client = prepared(world, stock=False)
        day = company_day(company)
        post(actor, company.pk, "invoice", delivery.pk, uuid.uuid4(), due_date=day)
        root, key, partner = (
            prefix(company) + "receivables/",
            "customer_id",
            delivery.order.customer_id,
        )
        amount = "20.0000"
    else:
        state, _ = supplier_setup(world)
        actor, company, *_, client, _, _ = state
        day = company_day(company)
        bill, _ = command(state, "bill", receive(state, "2"), "20", "RLS-BILL")
        root, key, partner = prefix_for(company), "supplier_id", bill.supplier_id
        amount = "20.0000"
    params = {key: str(partner), "from": day, "to": day}
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        report = client.get(root + "statement/", params)
        assert report.status_code == 200, report.content
        assert report.json()["closing_balance"] == amount and len(report.json()["lines"]) == 1
        exported = client.get(root + "statement/export/", params)
        assert exported.status_code == 200 and exported.has_header("Content-Disposition")
