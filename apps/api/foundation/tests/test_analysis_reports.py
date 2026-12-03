"""Sales and purchase analysis: period totals per partner or item that tie out, with CSV export."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection

from accounting import payables, receivables
from accounting.analysis import apportion
from accounting.payables import post_matched_bill, post_service_credit, post_unmatched_bill
from accounting.payables import reverse as reverse_payable
from accounting.receivables import ACCOUNT_KINDS, configure, post, post_return
from accounting.receivables import post_service_credit as customer_credit
from accounting.receivables import reverse as reverse_receivable
from accounting.services import save_account
from accounting.valuation import company_day
from foundation.csv_export import text_cell
from foundation.models import AuditEvent
from foundation.tenancy import tenant_scope
from masters.models import Item, Partner
from masters.services import save_master
from purchasing.fulfillment import issue_order
from purchasing.models import PurchaseOrder
from purchasing.services import decide_requisition, save_requisition, submit_requisition
from sales.services import confirm, fulfill

from .test_customer_returns import payload
from .test_payables import command, supplier_setup
from .test_purchasing import values
from .test_receivables import prefix, prepared
from .test_receivables_opening import api_body, opening_body
from .test_report_exports import INJECTION, assert_export_grants, disable_modules, parse
from .test_sales_fulfillment import sales_state
from .test_supplier_matching import prefix_for, second_receipt
from .test_supplier_opening import opening_values, post_opening_api
from .test_valuation import receive, return_stock

pytestmark = pytest.mark.django_db
ZERO = "0.0000"


def money(value):
    return f"{Decimal(value):.4f}"


def analysis(client, root, group, day_from, day_to, suffix="analysis/"):
    return client.get(root + suffix, {"from": day_from, "to": day_to, "group": group})


def rows_by_code(report):
    return {row["code"]: row for row in report["results"]}


def figures(row, measure):
    return (row[measure], row["credits"], row["net"])


def sales_history(world, monkeypatch):
    """Two customers and two items: partial invoices, a return, a service credit, a reversal
    inside the range, a reversal after it and an opening batch dated before it."""
    actor, company, paper, warehouse, first_order, client, _ = sales_state(world)
    labor = Item.objects.get(code="LABOR")
    purchase = PurchaseOrder.objects.get(company=company)
    stock = (actor, company, paper, warehouse, purchase, client)
    second_receipt(world, stock, "2")
    second_receipt(world, stock, "2")
    mappings = {
        f"{field}_id": save_account(
            actor, company.pk, {"code": field, "name": field, "kind": kind, "is_active": True}
        ).pk
        for field, kind in ACCOUNT_KINDS.items()
    }
    configure(actor, company.pk, mappings)
    buyer = Partner.objects.get(code="CUST")
    other = save_master(
        Partner, actor, company.pk, {"code": "BUYER2", "name": "Second buyer", "is_customer": True}
    )
    equity = save_account(
        actor,
        company.pk,
        {"code": "OPEN-AR", "name": "Opening equity", "kind": "equity", "is_active": True},
    )
    # Opening balances are dated before the analysed range and are not period activity.
    body = opening_body(company, equity)
    for document in body["documents"]:
        document["customer_code"] = "BUYER2" if document["customer_code"] == "SECOND" else "CUST"
    opening = client.post(prefix(company) + "receivables/opening/", api_body(body), format="json")
    assert opening.status_code == 201, opening.data
    second_order, _ = confirm(
        actor,
        company.pk,
        other.pk,
        uuid.uuid4(),
        [
            {"item_id": paper.pk, "quantity": "2", "unit_price": "15"},
            {"item_id": labor.pk, "quantity": "2", "unit_price": "7.5"},
        ],
    )
    day = company_day(company)
    when = {"date": day}
    monkeypatch.setattr(receivables, "company_day", lambda company: when["date"])

    def at(offset):
        when["date"] = day + timedelta(days=offset)

    def invoice(order, quantities_by_item):
        order.refresh_from_db()
        lines = {line.item_id: line for line in order.lines.all()}
        delivery, _ = fulfill(
            actor,
            company.pk,
            order.pk,
            order.version,
            uuid.uuid4(),
            [
                {"order_line_id": str(lines[item.pk].pk), "quantity": quantity}
                for item, quantity in quantities_by_item
            ],
            warehouse_id=warehouse.pk
            if any(i.kind == "stock" for i, _ in quantities_by_item)
            else None,
        )
        return post(actor, company.pk, "invoice", delivery.pk, uuid.uuid4(), due_date=when["date"])[
            0
        ]

    at(0)
    first = invoice(first_order, [(paper, "1"), (labor, "2")])
    at(1)
    second = invoice(first_order, [(paper, "1"), (labor, "1")])
    third = invoice(second_order, [(paper, "2"), (labor, "1")])
    at(2)
    line = first.fulfillment.stock_document.entries.get()
    returned, _ = post_return(actor, company.pk, first.pk, **payload(line))
    allowance = save_account(
        actor,
        company.pk,
        {"code": "ALLOW", "name": "Allowances", "kind": "income", "is_active": True},
    )
    service, _ = customer_credit(
        actor,
        company.pk,
        second.pk,
        uuid.uuid4(),
        amount="5",
        account_id=allowance.pk,
        note="Price allowance",
    )
    at(3)
    fourth = invoice(second_order, [(labor, "1")])
    at(4)
    reverse_receivable(actor, company.pk, fourth.pk, uuid.uuid4(), "Wrong customer")
    fifth = invoice(first_order, [(paper, "1")])
    at(10)
    reverse_receivable(actor, company.pk, fifth.pk, uuid.uuid4(), "Cancelled later")
    documents = {
        "first": first,
        "second": second,
        "third": third,
        "returned": returned,
        "service": service,
    }
    return actor, company, client, day, buyer, other, paper, labor, documents


def test_sales_analysis_by_customer_and_item_close_on_each_other(world, monkeypatch):
    actor, company, client, day, buyer, other, paper, labor, documents = sales_history(
        world, monkeypatch
    )
    root = prefix(company) + "receivables/"
    end = day + timedelta(days=6)
    by_customer = analysis(client, root, "customer", day, end)
    assert by_customer.status_code == 200, by_customer.content
    customers = by_customer.json()
    assert customers["group"] == "customer" and customers["decimal_places"] == 2
    assert customers["currency"] and customers["from"] == str(day) and customers["to"] == str(end)
    # The invoice reversed after the range still counts; the one reversed inside it does not.
    assert [(row["code"], figures(row, "invoiced")) for row in customers["results"]] == [
        ("CUST", ("120.0000", "25.0000", "95.0000")),
        ("BUYER2", ("37.5000", ZERO, "37.5000")),
    ]
    assert customers["results"][0]["id"] == str(buyer.pk)
    assert customers["results"][1]["name"] == "Second buyer"
    assert customers["results"][0]["quantity_invoiced"] is None
    assert customers["results"][0]["average_net_price"] is None
    assert customers["totals"] == {
        "invoiced": "157.5000",
        "credits": "25.0000",
        "net": "132.5000",
        "quantity_invoiced": None,
        "quantity_credited": None,
    }
    by_item = analysis(client, root, "item", day, end).json()
    items = rows_by_code(by_item)
    assert [row["code"] for row in by_item["results"]] == ["PAPER", "LABOR", "(no item)"]
    assert figures(items["PAPER"], "invoiced") == ("90.0000", "20.0000", "70.0000")
    assert items["PAPER"]["id"] == str(paper.pk)
    assert (items["PAPER"]["quantity_invoiced"], items["PAPER"]["quantity_credited"]) == (
        "5.000000",
        "1.000000",
    )
    assert items["PAPER"]["average_net_price"] == "17.5000"
    assert figures(items["LABOR"], "invoiced") == ("67.5000", ZERO, "67.5000")
    assert (items["LABOR"]["quantity_invoiced"], items["LABOR"]["quantity_credited"]) == (
        "4.000000",
        "0.000000",
    )
    assert items["LABOR"]["average_net_price"] == "16.8750"
    # A service credit has no item: it lands on the single "(no item)" row.
    nothing = items["(no item)"]
    assert nothing["id"] is None and nothing["name"] == ""
    assert figures(nothing, "invoiced") == (ZERO, "5.0000", "-5.0000")
    assert nothing["quantity_invoiced"] == "0.000000" and nothing["average_net_price"] is None
    assert by_item["totals"]["invoiced"] == customers["totals"]["invoiced"]
    assert by_item["totals"]["credits"] == customers["totals"]["credits"]
    assert by_item["totals"]["net"] == customers["totals"]["net"] == "132.5000"
    assert by_item["totals"]["quantity_invoiced"] == "9.000000"
    assert by_item["totals"]["quantity_credited"] == "1.000000"

    # Both groupings tie out for every range, whichever documents and reversals it holds.
    for offset_from in (-3, 0, 1, 2, 3, 5):
        for offset_to in (0, 2, 4, 6, 12):
            if offset_to < offset_from:
                continue
            first, last = day + timedelta(days=offset_from), day + timedelta(days=offset_to)
            left = analysis(client, root, "customer", first, last).json()["totals"]
            right = analysis(client, root, "item", first, last).json()["totals"]
            assert [left[k] for k in ("invoiced", "credits", "net")] == [
                right[k] for k in ("invoiced", "credits", "net")
            ], (offset_from, offset_to)

    # Opening documents (dated the day before) are balances, not activity.
    early = analysis(client, root, "customer", day - timedelta(days=5), end).json()
    assert early["totals"] == customers["totals"]
    # The reversal dated after the first range subtracts its source in its own period.
    later = analysis(client, root, "customer", day, day + timedelta(days=10)).json()
    assert figures(rows_by_code(later)["CUST"], "invoiced") == ("100.0000", "25.0000", "75.0000")
    assert later["totals"]["net"] == "112.5000"
    # A reversal inside a range with its source cancels it exactly; alone it is negative.
    reversal_only = analysis(
        client, root, "customer", day + timedelta(days=10), day + timedelta(days=10)
    )
    assert figures(rows_by_code(reversal_only.json())["CUST"], "invoiced") == (
        "-20.0000",
        ZERO,
        "-20.0000",
    )
    # Credits only: the return credit note and the service credit, dated on the same day.
    credits_day = analysis(client, root, "item", day + timedelta(days=2), day + timedelta(days=2))
    result = rows_by_code(credits_day.json())
    assert figures(result["PAPER"], "invoiced") == (ZERO, "20.0000", "-20.0000")
    assert result["PAPER"]["quantity_credited"] == "1.000000"
    # Net amount and net quantity are both negative, so the average price stays positive.
    assert result["PAPER"]["average_net_price"] == "20.0000"
    assert figures(result["(no item)"], "invoiced") == (ZERO, "5.0000", "-5.0000")
    empty = analysis(client, root, "item", day + timedelta(days=20), day + timedelta(days=30))
    assert empty.json()["results"] == []
    assert empty.json()["totals"]["net"] == ZERO
    assert documents["returned"].amount == Decimal("20")


def test_sales_analysis_csv_has_rows_total_escaping_filename_and_audit(world, monkeypatch):
    actor, company, client, day, buyer, other, paper, labor, _ = sales_history(world, monkeypatch)
    Partner.objects.filter(pk=buyer.pk).update(name=INJECTION)
    Item.objects.filter(pk=paper.pk).update(name="@cmd")
    root = prefix(company) + "receivables/"
    end = day + timedelta(days=6)
    for group in ("customer", "item"):
        params = {"from": day, "to": end, "group": group}
        report = client.get(root + "analysis/", params).json()
        response = client.get(root + "analysis/export/", params)
        parsed = parse(response)
        assert response["Content-Disposition"] == (
            f'attachment; filename="tessuvra-sales-analysis-{group}-{day}-{end}.csv"'
        )
        *rows, total = parsed
        assert len(rows) == len(report["results"])
        label = "Customer" if group == "customer" else "Item"
        assert [row[f"{label} code"] for row in rows] == [r["code"] for r in report["results"]]
        # Like every export, a negative amount is a text cell and gets the formula-guard prefix.
        assert [row["Net"] for row in rows] == [text_cell(r["net"]) for r in report["results"]]
        assert total[f"{label} code"] == "Total" and total["Net"] == report["totals"]["net"]
        assert total["Invoiced"] == report["totals"]["invoiced"]
        assert {row["From"] for row in parsed} == {str(day)}
        assert {row["To"] for row in parsed} == {str(end)}
        if group == "customer":
            assert rows[0]["Customer name"] == "'" + INJECTION
            assert rows[0]["Quantity invoiced"] == "" and rows[0]["Average net price"] == ""
        else:
            assert rows[0]["Item name"] == "'@cmd"
            assert rows[0]["Quantity invoiced"] == "5.000000"
            assert rows[0]["Average net price"] == "17.5000"
            assert total["Quantity credited"] == "1.000000"
    events = AuditEvent.objects.filter(company=company, action="accounting.report_exported")
    assert [event.metadata for event in events.order_by("occurred_at")] == [
        {
            "report": "sales_analysis",
            "group": group,
            "date_from": str(day),
            "date_to": str(end),
            "rows": count,
        }
        for group, count in (("customer", 2), ("item", 3))
    ]
    reads = ["finance.read", "receivables.read"]
    params = {"from": day, "to": end, "group": "item"}
    assert_export_grants(
        world,
        actor,
        company,
        client,
        [(root + "analysis/export/", params, reads, "finance.export")],
    )


def test_sales_analysis_validation_scope_and_row_limit(world, monkeypatch):
    actor, company, client, day, *_ = sales_history(world, monkeypatch)
    root = prefix(company) + "receivables/"
    good = {"from": day, "to": day, "group": "customer"}
    for path in ("analysis/", "analysis/export/"):
        assert client.get(root + path, good).status_code == 200, path
        for missing in good:
            params = {key: value for key, value in good.items() if key != missing}
            assert client.get(root + path, params).status_code == 400, (path, missing)
        assert client.get(root + path, {**good, "group": "supplier"}).status_code == 400
        assert client.get(root + path, {**good, "group": ""}).status_code == 400
        assert client.get(root + path, {**good, "from": day + timedelta(days=1)}).status_code == 400
        assert client.get(root + path, {**good, "from": "wrong"}).status_code == 400
        assert client.get(root + path, {**good, "extra": "1"}).status_code == 400
    client.force_login(world[1])
    assert client.get(root + "analysis/", good).status_code == 403
    client.force_login(world[2])
    assert client.get(root + "analysis/", good).status_code == 404
    client.force_login(actor)
    disable_modules(actor, company)
    assert client.get(root + "analysis/", good).status_code == 200
    assert client.get(root + "analysis/export/", good).status_code == 200
    monkeypatch.setattr("accounting.analysis.MAX_ANALYSIS_ROWS", 1)
    limited = client.get(root + "analysis/", {**good, "to": day + timedelta(days=6)})
    assert limited.status_code == 400 and "Narrow the dates" in str(limited.json())
    assert (
        client.get(root + "analysis/export/", {**good, "to": day + timedelta(days=6)}).status_code
        == 400
    )


def test_apportion_splits_exactly_by_weight():
    assert apportion(Decimal("10"), [Decimal(1)] * 3, 2) == [
        Decimal("3.34"),
        Decimal("3.33"),
        Decimal("3.33"),
    ]
    parts = apportion(Decimal("0.05"), [Decimal(1), Decimal(1), Decimal(1)], 2)
    assert sum(parts) == Decimal("0.05") and sorted(parts) == [
        Decimal("0.01"),
        Decimal("0.02"),
        Decimal("0.02"),
    ]
    assert apportion(Decimal("7"), [Decimal(0), Decimal(0)], 2) == [Decimal("3.50")] * 2
    assert apportion(Decimal("9.99"), [Decimal("2"), Decimal("1")], 2) == [
        Decimal("6.66"),
        Decimal("3.33"),
    ]
    assert apportion(Decimal("5"), [Decimal("3")], 2) == [Decimal("5.00")]


def order_for(world, state, item, supplier, price):
    owner, company, *_ = state
    requester = world[1]
    row = save_requisition(requester, company.pk, values(item), client_token=uuid.uuid4())[0]
    submit_requisition(requester, company.pk, row.pk, 1)
    decide_requisition(owner, company.pk, row.pk, 2, True)
    row.refresh_from_db()
    prices = [{"line_id": str(row.lines.get().pk), "unit_price": price}]
    return issue_order(owner, company.pk, row.pk, row.version, supplier.pk, prices)[0]


def received(world, state, item, supplier, price, quantity="2"):
    order = order_for(world, state, item, supplier, price)
    return receive((*state[:4], order, *state[5:]), quantity)


def purchase_history(world, monkeypatch):
    """Two suppliers and items: a whole-receipt bill, a bill matched across two receipts, unmatched
    bills (one reversed inside the range, one after it), a return credit, a service credit and an
    opening batch dated before the range."""
    state, _ = supplier_setup(world)
    owner, company, paper, _, order, client, *_ = state
    supplier = order.supplier
    ink = save_master(
        Item,
        owner,
        company.pk,
        {"code": "INK", "name": "Ink", "kind": "stock", "base_unit_id": paper.base_unit_id},
    )
    other = save_master(
        Partner, owner, company.pk, {"code": "SUP2", "name": "Second supplier", "is_supplier": True}
    )
    opening = post_opening_api(client, prefix_for(company) + "opening/", opening_values(state))
    assert opening.status_code == 201, opening.data
    first = receive(state, "2")
    ink_receipt = received(world, state, ink, supplier, "10")
    paper_receipt = received(world, state, paper, supplier, "11")
    other_receipt = received(world, state, ink, other, "10")
    expense = save_account(
        owner,
        company.pk,
        {"code": "EXP-A", "name": "Office costs", "kind": "expense", "is_active": True},
    )
    allowance = save_account(
        owner,
        company.pk,
        {"code": "ALLOW-P", "name": "Allowances", "kind": "income", "is_active": True},
    )
    day = company_day(company)
    when = {"date": day}
    monkeypatch.setattr(payables, "company_day", lambda company: when["date"])

    def at(offset):
        when["date"] = day + timedelta(days=offset)

    def unmatched(reference, amount):
        return post_unmatched_bill(
            owner,
            company.pk,
            uuid.uuid4(),
            supplier.pk,
            reference,
            amount,
            when["date"] + timedelta(days=10),
            expense.pk,
        )[0]

    at(0)
    whole, _ = command(state, "bill", first, "27", "BILL-1")
    at(1)
    matched = post_matched_bill(
        owner,
        company.pk,
        uuid.uuid4(),
        "BILL-2",
        "34",
        when["date"],
        [
            {"receipt_line_id": str(ink_receipt.lines.get().pk), "quantity": "2"},
            {"receipt_line_id": str(paper_receipt.lines.get().pk), "quantity": "1"},
        ],
    )[0]
    split, _ = command(state, "bill", other_receipt, "22", "BILL-5")
    at(2)
    returned = return_stock(state, first)
    credit, _ = command(state, "credit", returned, "12.35", "RC-1")
    service, _ = post_service_credit(
        owner,
        company.pk,
        whole.pk,
        uuid.uuid4(),
        reference="SC-1",
        amount="2",
        account_id=allowance.pk,
        note="Allowance",
    )
    cancelled = unmatched("UNM-1", "40")
    at(3)
    reverse_payable(owner, company.pk, cancelled.pk, uuid.uuid4(), "Entered twice")
    at(4)
    later = unmatched("UNM-2", "15")
    at(10)
    reverse_payable(owner, company.pk, later.pk, uuid.uuid4(), "Cancelled later")
    documents = {"whole": whole, "matched": matched, "split": split, "credit": credit}
    return state, client, company, day, supplier, other, paper, ink, documents


def test_purchase_analysis_by_supplier_and_item_close_on_each_other(world, monkeypatch):
    state, client, company, day, supplier, other, paper, ink, documents = purchase_history(
        world, monkeypatch
    )
    root = prefix_for(company)
    end = day + timedelta(days=6)
    by_supplier = analysis(client, root, "supplier", day, end)
    assert by_supplier.status_code == 200, by_supplier.content
    suppliers = by_supplier.json()
    assert suppliers["group"] == "supplier" and suppliers["decimal_places"] == 2
    assert [(row["code"], figures(row, "billed")) for row in suppliers["results"]] == [
        (supplier.code, ("76.0000", "14.3500", "61.6500")),
        ("SUP2", ("22.0000", ZERO, "22.0000")),
    ]
    assert suppliers["results"][0]["id"] == str(supplier.pk)
    assert suppliers["results"][0]["quantity_billed"] is None
    assert suppliers["totals"] == {
        "billed": "98.0000",
        "credits": "14.3500",
        "net": "83.6500",
        "quantity_billed": None,
        "quantity_credited": None,
    }
    by_item = analysis(client, root, "item", day, end).json()
    items = rows_by_code(by_item)
    assert [row["code"] for row in by_item["results"]] == ["INK", "PAPER", "(no item)"]
    # The matched bill's 34.00 splits 20:11 by matched cost into exact cents.
    assert figures(items["INK"], "billed") == ("43.9400", ZERO, "43.9400")
    assert (items["INK"]["quantity_billed"], items["INK"]["quantity_credited"]) == (
        "4.000000",
        "0.000000",
    )
    assert items["INK"]["average_net_price"] == "10.9850"
    assert figures(items["PAPER"], "billed") == ("39.0600", "12.3500", "26.7100")
    assert (items["PAPER"]["quantity_billed"], items["PAPER"]["quantity_credited"]) == (
        "3.000000",
        "1.000000",
    )
    assert items["PAPER"]["average_net_price"] == "13.3550"
    # Unmatched bills and service credits have no item.
    nothing = items["(no item)"]
    assert nothing["id"] is None
    assert figures(nothing, "billed") == ("15.0000", "2.0000", "13.0000")
    assert nothing["quantity_billed"] == "0.000000" and nothing["average_net_price"] is None
    for key in ("billed", "credits", "net"):
        assert by_item["totals"][key] == suppliers["totals"][key]
    assert by_item["totals"]["quantity_billed"] == "7.000000"
    for offset_from in (-3, 0, 1, 2, 3, 5):
        for offset_to in (0, 2, 4, 6, 12):
            if offset_to < offset_from:
                continue
            first, last = day + timedelta(days=offset_from), day + timedelta(days=offset_to)
            left = analysis(client, root, "supplier", first, last).json()["totals"]
            right = analysis(client, root, "item", first, last).json()["totals"]
            assert [left[k] for k in ("billed", "credits", "net")] == [
                right[k] for k in ("billed", "credits", "net")
            ], (offset_from, offset_to)
    # The opening bill is dated before the range and is a balance, not activity.
    early = analysis(client, root, "supplier", day - timedelta(days=5), end).json()
    assert early["totals"] == suppliers["totals"]
    # An unmatched bill reversed after the first range is subtracted in its own period.
    on_reversal = analysis(client, root, "item", day + timedelta(days=10), day + timedelta(days=10))
    assert figures(rows_by_code(on_reversal.json())["(no item)"], "billed") == (
        "-15.0000",
        ZERO,
        "-15.0000",
    )
    assert documents["credit"].amount == Decimal("12.35")


def test_purchase_analysis_csv_grants_validation_and_scope(world, monkeypatch):
    state, client, company, day, supplier, other, paper, ink, _ = purchase_history(
        world, monkeypatch
    )
    owner = state[0]
    root = prefix_for(company)
    end = day + timedelta(days=6)
    Partner.objects.filter(pk=other.pk).update(name=INJECTION)
    params = {"from": day, "to": end, "group": "supplier"}
    response = client.get(root + "analysis/export/", params)
    *rows, total = parse(response)
    assert response["Content-Disposition"] == (
        f'attachment; filename="tessuvra-purchase-analysis-supplier-{day}-{end}.csv"'
    )
    assert [row["Supplier code"] for row in rows] == [supplier.code, "SUP2"]
    assert rows[1]["Supplier name"] == "'" + INJECTION
    assert [row["Billed"] for row in rows] == ["76.0000", "22.0000"]
    assert (total["Supplier code"], total["Net"]) == ("Total", "83.6500")
    item_params = {**params, "group": "item"}
    *item_rows, item_total = parse(client.get(root + "analysis/export/", item_params))
    assert [row["Item code"] for row in item_rows] == ["INK", "PAPER", "(no item)"]
    assert item_rows[0]["Quantity billed"] == "4.000000"
    assert item_rows[1]["Average net price"] == "13.3550"
    assert item_total["Quantity billed"] == "7.000000" and item_total["Net"] == "83.6500"
    events = AuditEvent.objects.filter(company=company, action="accounting.report_exported")
    assert [event.metadata for event in events.order_by("occurred_at")] == [
        {
            "report": "purchase_analysis",
            "group": group,
            "date_from": str(day),
            "date_to": str(end),
            "rows": count,
        }
        for group, count in (("supplier", 2), ("item", 3))
    ]
    reads = ["finance.read", "payables.read"]
    assert_export_grants(
        world,
        owner,
        company,
        client,
        [(root + "analysis/export/", params, reads, "finance.export")],
    )
    for path in ("analysis/", "analysis/export/"):
        for missing in params:
            query = {key: value for key, value in params.items() if key != missing}
            assert client.get(root + path, query).status_code == 400, (path, missing)
        assert client.get(root + path, {**params, "group": "customer"}).status_code == 400
        assert (
            client.get(root + path, {**params, "from": end + timedelta(days=1)}).status_code == 400
        )
        assert client.get(root + path, {**params, "extra": "1"}).status_code == 400
    client.force_login(world[2])
    assert client.get(root + "analysis/", params).status_code == 404
    client.force_login(owner)
    with monkeypatch.context() as patch:
        patch.setattr("accounting.analysis.MAX_ANALYSIS_ROWS", 1)
        assert client.get(root + "analysis/", params).status_code == 400
        assert client.get(root + "analysis/export/", params).status_code == 400
    disable_modules(owner, company)
    assert client.get(root + "analysis/", params).status_code == 200
    assert client.get(root + "analysis/export/", params).status_code == 200


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("side", ["customer", "supplier"])
def test_postgres_runtime_role_reads_analysis_and_exports(world, runtime_role, side):
    if connection.vendor != "postgresql":
        pytest.skip("Restricted runtime role needs PostgreSQL.")
    if side == "customer":
        actor, company, delivery, _, client = prepared(world, stock=False)
        day = company_day(company)
        post(actor, company.pk, "invoice", delivery.pk, uuid.uuid4(), due_date=day)
        root, groups, expected = prefix(company) + "receivables/", ("customer", "item"), "20.0000"
    else:
        state, _ = supplier_setup(world)
        actor, company, *_, client, _, _ = state
        day = company_day(company)
        command(state, "bill", receive(state, "2"), "20", "RLS-BILL")
        root, groups, expected = prefix_for(company), ("supplier", "item"), "20.0000"
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        for group in groups:
            params = {"from": day, "to": day, "group": group}
            report = client.get(root + "analysis/", params)
            assert report.status_code == 200, report.content
            assert report.json()["totals"]["net"] == expected
            exported = client.get(root + "analysis/export/", params)
            assert exported.status_code == 200 and exported.has_header("Content-Disposition")
