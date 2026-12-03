"""Item stock card: per warehouse and item movement history that closes on the stock balances."""

import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.db import connection

from accounting.valuation import company_day
from foundation.models import CompanyRole, Membership
from foundation.tenancy import tenant_scope
from masters.models import Item, Unit
from masters.services import save_master
from purchasing.fulfillment import save_warehouse
from purchasing.inventory import post_document, reverse_document
from purchasing.models import StockMovement

from .test_inventory import post, stock
from .test_receivables import prefix
from .test_report_exports import (
    INJECTION,
    assert_export_grants,
    audit_events,
    disable_modules,
    parse,
)
from .test_sales import url as sales_url
from .test_sales_fulfillment import request_values, sales_state
from .test_stock_corrections import body

pytestmark = pytest.mark.django_db
READS = ["inventory.read", "catalog.read"]


class Clock:
    """Backdate new movements to chosen company-local days, keeping their creation order."""

    def __init__(self, company):
        self.zone = ZoneInfo(company.timezone)
        self.seen = set()
        self.tick = 0

    def at(self, day):
        # The immutability triggers would refuse to move retained movements; a test-only
        # superuser session switch lets the fixture redate them without touching production.
        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute("SET session_replication_role = replica")
            try:
                for movement in StockMovement.objects.exclude(pk__in=self.seen).order_by(
                    "occurred_at", "id"
                ):
                    self.tick += 1
                    stamp = datetime.combine(day, time(12), self.zone) + timedelta(
                        seconds=self.tick
                    )
                    StockMovement.objects.filter(pk=movement.pk).update(occurred_at=stamp)
                    self.seen.add(movement.pk)
            finally:
                if connection.vendor == "postgresql":
                    cursor.execute("SET session_replication_role = DEFAULT")


def card(client, company, warehouse, item, day_from, day_to, suffix="", **extra):
    params = {
        "warehouse_id": warehouse.pk,
        "item_id": item.pk,
        "from": day_from,
        "to": day_to,
        **extra,
    }
    return client.get(prefix(company) + f"stock-movements/card/{suffix}", params)


def history(world):
    """Two warehouses with every manual source and dated movements; returns the pieces."""
    state = stock(world)
    actor, company, item, main, second, order, receipt, client = state
    today = company_day(company)
    clock = Clock(company)
    clock.at(today - timedelta(days=9))
    route = prefix(company) + "stock-corrections/"
    opening = client.post(route, body(company, second, item, "10", "opening"), format="json")
    assert opening.status_code == 201, opening.data
    clock.at(today - timedelta(days=8))
    issue, _ = post(state, "issue", "2", source_warehouse_id=second.pk)
    clock.at(today - timedelta(days=7))
    transfer, _ = post(
        state, "transfer", "3", source_warehouse_id=second.pk, destination_warehouse_id=main.pk
    )
    clock.at(today - timedelta(days=6))
    supplier_return, _ = post(state, "supplier_return", "1")
    clock.at(today - timedelta(days=5))
    count = client.post(route, body(company, second, item, "4"), format="json")
    assert count.status_code == 201, count.data
    clock.at(today - timedelta(days=4))
    reverse_document(actor, company.pk, count.json()["id"], 1, "Count entered in error")
    clock.at(today - timedelta(days=3))
    reverse_document(actor, company.pk, supplier_return.pk, 1, "Return cancelled")
    clock.at(today - timedelta(days=2))
    return state, clock, today, {"opening": opening.json()["id"], "count": count.json()["id"]}


def local_day(movement, company):
    return movement.occurred_at.astimezone(ZoneInfo(company.timezone)).date()


def test_card_lists_every_source_with_running_quantity_and_links(world):
    state, _, today, ids = history(world)
    actor, company, item, main, second, order, receipt, client = state
    response = card(client, company, second, item, today - timedelta(days=10), today)
    assert response.status_code == 200, response.content
    data = response.json()
    assert data["warehouse"] == {"id": str(second.pk), "code": "SECOND", "name": second.name}
    assert data["item"]["code"] == item.code and data["item"]["unit_code"]
    assert data["item"]["unit_decimal_places"] == item.base_unit.decimal_places
    assert data["from"] == str(today - timedelta(days=10)) and data["to"] == str(today)
    assert data["valuation_active"] is False and data["currency"] is None
    assert data["opening_quantity"] == "0.000000" and data["opening_value"] is None
    lines = data["lines"]
    assert [line["source"] for line in lines] == [
        "opening",
        "issue",
        "transfer",
        "count",
        "reversal",
    ]
    assert [line["document_kind"] for line in lines] == [
        "Opening stock",
        "Stock issue",
        "Warehouse transfer",
        "Stock count adjustment",
        "Stock count adjustment",
    ]
    assert [(line["quantity_in"], line["quantity_out"]) for line in lines] == [
        ("10.000000", "0.000000"),
        ("0.000000", "2.000000"),
        ("0.000000", "3.000000"),
        ("0.000000", "1.000000"),
        ("1.000000", "0.000000"),
    ]
    assert [line["running_quantity"] for line in lines] == [
        "10.000000",
        "8.000000",
        "5.000000",
        "4.000000",
        "5.000000",
    ]
    assert [line["date"] for line in lines] == [
        str(today - timedelta(days=n)) for n in (8, 7, 6, 4, 3)
    ]
    assert all(line["value_in"] is None and line["running_value"] is None for line in lines)
    assert lines[0]["number"].startswith("OB-") and lines[1]["number"].startswith("SI-")
    assert lines[3]["number"] == lines[4]["number"]
    assert [line["kind"] for line in lines] == [
        "stock_in",
        "stock_out",
        "stock_out",
        "stock_out",
        "undo_in",
    ]
    assert lines[3]["reversal_id"] == lines[4]["movement_id"]
    assert lines[4]["reverses_id"] == lines[3]["movement_id"]
    assert lines[3]["reverses_id"] is None and lines[4]["reversal_id"] is None
    assert lines[3]["stock_document_id"] == ids["count"] and lines[3]["receipt_id"] is None
    assert data["total_in"] == "11.000000" and data["total_out"] == "6.000000"
    assert data["closing_quantity"] == "5.000000" and data["closing_value"] is None

    other = card(client, company, main, item, today - timedelta(days=10), today).json()
    assert [line["source"] for line in other["lines"]] == [
        "receipt",
        "transfer",
        "supplier_return",
        "reversal",
    ]
    assert [line["document_kind"] for line in other["lines"]][-1] == "Supplier return"
    assert [line["running_quantity"] for line in other["lines"]] == [
        "2.000000",
        "5.000000",
        "4.000000",
        "5.000000",
    ]
    receipt_line = other["lines"][0]
    assert (
        receipt_line["receipt_id"] == str(receipt.pk) and receipt_line["stock_document_id"] is None
    )
    assert receipt_line["number"] == receipt.number
    assert receipt_line["reference"] == order.number
    assert other["lines"][2]["reversal_id"] == other["lines"][3]["movement_id"]
    assert other["closing_quantity"] == "5.000000"


def test_opening_quantity_and_closing_follow_the_chosen_dates_and_the_balances(world):
    state, _, today, _ = history(world)
    actor, company, item, main, second, order, receipt, client = state
    for warehouse in (main, second):
        movements = list(StockMovement.objects.filter(warehouse=warehouse, item=item))
        for offset in range(-12, 4):
            day = today + timedelta(days=offset)
            expected = sum(m.quantity for m in movements if local_day(m, company) <= day)
            before = sum(m.quantity for m in movements if local_day(m, company) < day)
            report = card(client, company, warehouse, item, day, day).json()
            assert Decimal(report["closing_quantity"]) == expected, (warehouse.code, day)
            assert Decimal(report["opening_quantity"]) == before, (warehouse.code, day)
            running = Decimal(report["opening_quantity"])
            for line in report["lines"]:
                running += Decimal(line["quantity_in"]) - Decimal(line["quantity_out"])
                assert Decimal(line["running_quantity"]) == running
            assert running == expected
    later = card(client, company, second, item, today - timedelta(days=6), today).json()
    assert later["opening_quantity"] == "8.000000"
    assert [line["source"] for line in later["lines"]] == ["transfer", "count", "reversal"]
    assert later["lines"][0]["running_quantity"] == "5.000000"
    future = card(
        client, company, second, item, today + timedelta(days=1), today + timedelta(days=2)
    ).json()
    assert future["opening_quantity"] == future["closing_quantity"] == "5.000000"
    assert future["lines"] == []
    balances = client.get(prefix(company) + "stock-balances/").json()["results"]
    assert len(balances) == 2
    names = {str(main.pk): main, str(second.pk): second}
    for row in balances:
        current = card(client, company, names[row["warehouse_id"]], item, today, today)
        assert current.json()["closing_quantity"] == row["quantity"], row["warehouse_code"]


def test_movements_belong_to_their_company_local_day(world):
    state = stock(world)
    actor, company, item, main, second, order, receipt, client = state
    today = company_day(company)
    zone = ZoneInfo(company.timezone)
    movement = StockMovement.objects.get(warehouse=main, item=item)
    late = datetime.combine(today - timedelta(days=3), time(23, 59, 59), zone)
    StockMovement.objects.filter(pk=movement.pk).update(occurred_at=late)
    on_day = card(
        client, company, main, item, today - timedelta(days=3), today - timedelta(days=3)
    ).json()
    assert len(on_day["lines"]) == 1 and on_day["lines"][0]["date"] == str(
        today - timedelta(days=3)
    )
    after = card(client, company, main, item, today - timedelta(days=2), today).json()
    assert after["opening_quantity"] == "2.000000" and after["lines"] == []
    early = datetime.combine(today - timedelta(days=2), time(0, 0, 0), zone)
    StockMovement.objects.filter(pk=movement.pk).update(occurred_at=early)
    assert (
        card(
            client, company, main, item, today - timedelta(days=3), today - timedelta(days=3)
        ).json()["lines"]
        == []
    )
    moved = card(
        client, company, main, item, today - timedelta(days=2), today - timedelta(days=2)
    ).json()
    assert moved["opening_quantity"] == "0.000000" and len(moved["lines"]) == 1


def test_validation_scope_and_line_cap(world, monkeypatch):
    state = stock(world)
    actor, company, item, main, second, order, receipt, client = state
    foreign_owner, foreign = world[2], world[4]
    today = company_day(company)
    base = prefix(company) + "stock-movements/card/"
    good = {
        "warehouse_id": str(main.pk),
        "item_id": str(item.pk),
        "from": str(today),
        "to": str(today),
    }
    for path in (base, base + "export/"):
        assert client.get(path, good).status_code == 200
        for missing in good:
            partial = {key: value for key, value in good.items() if key != missing}
            assert client.get(path, partial).status_code == 400, (path, missing)
        assert client.get(path, {**good, "from": str(today + timedelta(days=1))}).status_code == 400
        assert client.get(path, {**good, "from": "yesterday"}).status_code == 400
        assert client.get(path, {**good, "item_id": "not-a-uuid"}).status_code == 400
        assert client.get(path, {**good, "page": 1}).status_code == 400
        assert client.get(path, {**good, "warehouse_id": str(uuid.uuid4())}).status_code == 404
        assert client.get(path, {**good, "item_id": str(uuid.uuid4())}).status_code == 404
    with tenant_scope(foreign_owner, foreign.tenant_id):
        warehouse = save_warehouse(foreign_owner, foreign.pk, {"code": "BETA", "name": "Beta wh"})
        unit = save_master(Unit, foreign_owner, foreign.pk, {"code": "BX", "name": "Box"})
        theirs = save_master(
            Item,
            foreign_owner,
            foreign.pk,
            {"code": "BETA-1", "name": "Beta item", "kind": "stock", "base_unit_id": unit.pk},
        )
    for path in (base, base + "export/"):
        assert client.get(path, {**good, "warehouse_id": str(warehouse.pk)}).status_code == 404
        assert client.get(path, {**good, "item_id": str(theirs.pk)}).status_code == 404
    client.force_login(foreign_owner)
    assert client.get(base, good).status_code == 404
    client.force_login(actor)

    # A cap asks for narrower dates and exports nothing.
    post(state, "issue", "1")
    post(state, "transfer", "1", destination_warehouse_id=second.pk)
    Clock(company).at(today - timedelta(days=1))
    monkeypatch.setattr("purchasing.stock_card.MAX_CARD_LINES", 2)
    exports = len(audit_events(company, "inventory.report_exported"))
    for path in (base, base + "export/"):
        capped = client.get(path, {**good, "from": str(today - timedelta(days=1))})
        assert capped.status_code == 400, capped.content
        assert "Narrow the dates" in str(capped.json())
        assert not capped.has_header("Content-Disposition")
        assert client.get(path, good).status_code == 200
    assert len(audit_events(company, "inventory.report_exported")) == exports + 1


def test_read_grants_and_disabled_module_history(world):
    state = stock(world)
    actor, company, item, main, second, order, receipt, client = state
    today = company_day(company)
    reader = world[1]
    member = Membership.objects.get(user=reader, company=company)
    for grants, expected in [
        ([], 403),
        (["inventory.read"], 403),
        (["catalog.read"], 403),
        (READS, 200),
    ]:
        role, _ = CompanyRole.objects.update_or_create(
            company=company, name="Card check", defaults={"permissions": grants}
        )
        Membership.objects.filter(pk=member.pk).update(custom_role=role)
        client.force_login(reader)
        assert card(client, company, main, item, today, today).status_code == expected, grants
    client.force_login(actor)
    disable_modules(actor, company)
    assert card(client, company, main, item, today, today).status_code == 200
    assert card(client, company, main, item, today, today, "export/").status_code == 200


def test_export_grants(world):
    state = stock(world)
    actor, company, item, main, second, order, receipt, client = state
    today = company_day(company)
    path = prefix(company) + "stock-movements/card/export/"
    params = {
        "warehouse_id": str(main.pk),
        "item_id": str(item.pk),
        "from": str(today),
        "to": str(today),
    }
    assert_export_grants(world, actor, company, client, [(path, params, READS, "inventory.export")])


def test_csv_export_rows_escaping_filename_and_activity(world):
    state, _, today, _ = history(world)
    actor, company, item, main, second, order, receipt, client = state
    Item.objects.filter(pk=item.pk).update(name=INJECTION)
    response = card(client, company, second, item, today - timedelta(days=7), today, "export/")
    rows = parse(response)
    assert response["Content-Disposition"] == (
        f'attachment; filename="tessuvra-stock-card-SECOND-{item.code}-{today}.csv"'
    )
    data = card(client, company, second, item, today - timedelta(days=7), today).json()
    assert len(rows) == len(data["lines"]) + 2 == 6
    opening, *lines, closing = rows
    assert opening["Source"] == "Opening balance" and opening["Date"] == str(
        today - timedelta(days=7)
    )
    assert opening["Running quantity"] == data["opening_quantity"] == "10.000000"
    assert opening["Quantity in"] == opening["Quantity out"] == opening["Running value"] == ""
    assert closing["Source"] == "Closing balance" and closing["Date"] == str(today)
    assert closing["Running quantity"] == data["closing_quantity"] == "5.000000"
    assert (
        closing["Quantity in"] == data["total_in"] and closing["Quantity out"] == data["total_out"]
    )
    for row, line in zip(lines, data["lines"], strict=True):
        assert row["Warehouse code"] == "SECOND" and row["Item code"] == item.code
        assert row["Item name"] == "'" + INJECTION and row["Unit"] == data["item"]["unit_code"]
        assert row["Date"] == line["date"] and row["Document"] == line["number"]
        assert (
            row["Quantity in"] == line["quantity_in"]
            and row["Quantity out"] == line["quantity_out"]
        )
        assert row["Running quantity"] == line["running_quantity"]
        assert row["Value in"] == row["Value out"] == row["Running value"] == ""
        assert row["Reverses movement"] == (line["reverses_id"] or "")
        assert row["Reversed by movement"] == (line["reversal_id"] or "")
    assert [row["Source"] for row in lines] == [
        "Stock issue",
        "Warehouse transfer",
        "Stock count adjustment",
        "Reversal",
    ]
    (event,) = audit_events(company, "inventory.report_exported")
    assert event.metadata == {
        "report": "stock_card",
        "filters": {
            "warehouse_id": str(second.pk),
            "item_id": str(item.pk),
            "from": str(today - timedelta(days=7)),
            "to": str(today),
        },
        "rows": 4,
    }
    # Codes are sanitised in the filename.
    Item.objects.filter(pk=item.pk).update(code="A/B C")
    odd = card(client, company, second, item, today, today, "export/")
    assert f"tessuvra-stock-card-SECOND-A-B-C-{today}.csv" in odd["Content-Disposition"]


def valued(world):
    state = sales_state(world)
    actor, company, item, warehouse, order, client, accounts = state
    return state, company, item, warehouse, order, client


def test_valued_card_has_running_value_and_closes_on_the_valuation_report(world):
    state, company, item, warehouse, order, client = valued(world)
    actor = state[0]
    today = company_day(company)
    endpoint = sales_url(company, f"{order.pk}/fulfillments/")
    dispatch = client.post(endpoint, request_values(order, warehouse), format="json")
    assert dispatch.status_code == 201, dispatch.data
    row = dispatch.json()
    undone = client.post(
        endpoint + f"{row['id']}/reverse/", {"reason": "Shipment entered twice"}, format="json"
    )
    assert undone.status_code == 200, undone.data
    post_document(
        actor,
        company.pk,
        "issue",
        uuid.uuid4(),
        [{"item_id": str(item.pk), "quantity": "1"}],
        "Workshop consumption",
        source_warehouse_id=warehouse.pk,
    )
    data = card(client, company, warehouse, item, today, today).json()
    assert data["valuation_active"] is True
    assert data["currency"] == "BDT" and data["decimal_places"] == 2
    assert data["opening_quantity"] == "0.000000" and data["opening_value"] == "0.0000"
    lines = data["lines"]
    assert [line["source"] for line in lines] == [
        "receipt",
        "sales_dispatch",
        "reversal",
        "issue",
    ]
    assert lines[1]["document_kind"] == "Sales dispatch"
    assert lines[1]["number"] == row["stock_document_number"]
    assert lines[1]["reference"] == f"{order.number} / {row['number']}"
    assert lines[2]["number"] == lines[1]["number"] and lines[2]["kind"] == "undo_in"
    assert lines[1]["reversal_id"] == lines[2]["movement_id"]
    assert lines[2]["reverses_id"] == lines[1]["movement_id"]
    assert [line["value_in"] for line in lines] == ["24.6900", "0.0000", "12.3500", "0.0000"]
    assert [line["value_out"] for line in lines] == ["0.0000", "12.3500", "0.0000", "12.3500"]
    assert [line["running_value"] for line in lines] == [
        "24.6900",
        "12.3400",
        "24.6900",
        "12.3400",
    ]
    assert [line["running_quantity"] for line in lines] == ["2.000000", "1.000000"] + [
        "2.000000",
        "1.000000",
    ]
    total_in = sum(Decimal(line["value_in"]) for line in lines)
    total_out = sum(Decimal(line["value_out"]) for line in lines)
    assert Decimal(data["opening_value"]) + total_in - total_out == Decimal(data["closing_value"])
    assert data["closing_value"] == lines[-1]["running_value"] == "12.3400"
    assert data["closing_quantity"] == lines[-1]["running_quantity"] == "1.000000"

    report = client.get(prefix(company) + "stock-values/", {"as_of": today}).json()
    (bucket,) = [r for r in report["results"] if r["item_code"] == item.code]
    assert bucket["value_after"] == data["closing_value"]
    assert bucket["quantity_after"] == data["closing_quantity"]
    balance = client.get(prefix(company) + "stock-balances/").json()["results"][0]
    assert balance["quantity"] == data["closing_quantity"]

    # Opening figures for a later start carry the value brought forward.
    later = card(
        client, company, warehouse, item, today + timedelta(days=1), today + timedelta(days=1)
    ).json()
    assert later["opening_quantity"] == later["closing_quantity"] == "1.000000"
    assert later["opening_value"] == later["closing_value"] == "12.3400"
    assert later["lines"] == []

    exported = parse(card(client, company, warehouse, item, today, today, "export/"))
    assert len(exported) == 6
    assert [row["Running value"] for row in exported] == [
        "0.0000",
        "24.6900",
        "12.3400",
        "24.6900",
        "12.3400",
        "12.3400",
    ]
    assert exported[1]["Value in"] == "24.6900" and exported[2]["Value out"] == "12.3500"
    assert exported[2]["Source"] == "Sales dispatch" and exported[3]["Source"] == "Reversal"

    # Costs need finance.read: a stock-only reader gets the quantities without them.
    reader = world[1]
    member = Membership.objects.get(user=reader, company=company)
    role, _ = CompanyRole.objects.update_or_create(
        company=company, name="Stock only", defaults={"permissions": READS}
    )
    Membership.objects.filter(pk=member.pk).update(custom_role=role)
    client.force_login(reader)
    plain = card(client, company, warehouse, item, today, today).json()
    assert plain["valuation_active"] is False and plain["closing_value"] is None
    assert plain["closing_quantity"] == "1.000000"
    assert all(line["running_value"] is None for line in plain["lines"])


@pytest.mark.django_db(transaction=True)
def test_postgres_runtime_role_reads_stock_card_and_export(world, runtime_role):
    if connection.vendor != "postgresql":
        pytest.skip("Restricted runtime role needs PostgreSQL.")
    state = stock(world)
    actor, company, item, main, second, order, receipt, client = state
    today = company_day(company)
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        report = card(client, company, main, item, today, today)
        assert report.status_code == 200, report.content
        assert report.json()["lines"] and report.json()["closing_quantity"] == "2.000000"
        exported = card(client, company, main, item, today, today, "export/")
        assert exported.status_code == 200 and exported.has_header("Content-Disposition")
