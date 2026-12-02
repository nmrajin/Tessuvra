from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection

from accounting.models import StockPosting
from accounting.services import save_account
from foundation.access import change_member, save_role
from foundation.models import AuditEvent, Membership
from foundation.tenancy import runtime_role_is_safe, tenant_scope
from masters.models import Item, Unit
from masters.services import save_master
from purchasing.fulfillment import balance, save_warehouse
from purchasing.models import StockDocument
from purchasing.stock_corrections import import_opening_stock

from .test_fulfillment import ordered
from .test_receivables import prefix
from .test_valuation import configured, net, receive

pytestmark = pytest.mark.django_db

HEADER = "warehouse_code,item_code,quantity,value\n"


def extras(owner, company):
    unit = save_master(Unit, owner, company.pk, {"code": "KG", "name": "Kilo", "decimal_places": 2})
    flour = save_master(
        Item, owner, company.pk, {"code": "FLOUR", "name": "Flour", "base_unit_id": unit.pk}
    )
    sugar = save_master(
        Item, owner, company.pk, {"code": "SUGAR", "name": "Sugar", "base_unit_id": unit.pk}
    )
    spare = save_warehouse(owner, company.pk, {"code": "SPARE", "name": "Spare warehouse"})
    return flour, sugar, spare


def upload(client, path, text):
    file = SimpleUploadedFile("opening.csv", text.encode("utf-8"), content_type="text/csv")
    return client.post(path, {"file": file}, format="multipart")


def rows_for(warehouse, spare, flour, sugar, with_value=False):
    suffix = {"value": "10.00"} if with_value else {}
    return [
        {"warehouse_code": warehouse.code, "item_code": flour.code, "quantity": "5.50", **suffix},
        {"warehouse_code": spare.code, "item_code": flour.code, "quantity": "2", **suffix},
        {"warehouse_code": warehouse.code, "item_code": sugar.code, "quantity": "1.25", **suffix},
    ]


def test_template_and_preview_report_each_row_without_writing(world):
    owner, company, item, warehouse, _, client = ordered(world)
    flour, sugar, spare = extras(owner, company)
    path = prefix(company) + "stock-corrections/opening/csv/"
    template = client.get(path)
    assert template.status_code == 200
    assert template.content.decode().strip() == "warehouse_code,item_code,quantity,value"
    text = (
        HEADER
        + f"{warehouse.code.lower()},{flour.code.lower()},5.50,\n"
        + f"NOWHERE,{flour.code},1,\n"
        + f"{warehouse.code},MISSING,1,\n"
        + f"{warehouse.code},{sugar.code},1.255,\n"
        + f"{spare.code},{sugar.code},0,\n"
        + f"{spare.code},{sugar.code},-1,\n"
        + f"{warehouse.code},{flour.code},3,\n"
        + f"{warehouse.code},{sugar.code},2,4\n"
    )
    response = upload(client, path, text)
    assert response.status_code == 200, response.data
    data = response.json()
    assert data["rows"] == 8 and data["valid"] is False and data["valuation_active"] is False
    assert data["lines"][0] == {
        "line": 2,
        "warehouse_code": warehouse.code,
        "item_code": flour.code,
        "quantity": "5.500000",
        "value": None,
        "errors": [],
    }
    by_line = {}
    for issue in data["issues"]:
        by_line.setdefault(issue["line"], []).append(issue["message"])
    assert "warehouse" in by_line[3][0]
    assert "item" in by_line[4][0]
    assert "decimal places" in by_line[5][0]
    assert 6 in by_line and 7 in by_line
    assert "already appear" in by_line[8][0]
    assert "not active" in by_line[9][0]
    assert not StockDocument.objects.exists()


def test_preview_flags_stock_history_and_missing_value_when_valued(world):
    state = configured(world)
    owner, company, item, warehouse, _, client, _, _ = state
    flour, _, _ = extras(owner, company)
    path = prefix(company) + "stock-corrections/opening/csv/"
    data = upload(client, path, HEADER + f"{warehouse.code},{flour.code},3,\n").json()
    assert data["valuation_active"] is True and data["decimal_places"] == 2
    assert "total value" in data["issues"][0]["message"]
    receive(state)
    after = upload(client, path, HEADER + f"{warehouse.code},{item.code},3,5\n").json()
    assert after["valid"] is False
    assert "stock history" in after["issues"][0]["message"]
    assert not StockDocument.objects.filter(kind="opening").exists()


def test_import_creates_one_opening_per_row_and_replays(world):
    owner, company, item, warehouse, _, client = ordered(world)
    flour, sugar, spare = extras(owner, company)
    path = prefix(company) + "stock-corrections/opening/import/"
    body = {"client_token": str(uuid4()), "rows": rows_for(warehouse, spare, flour, sugar)}
    created = client.post(path, body, format="json")
    assert created.status_code == 201, created.data
    assert created.json()["count"] == 3
    assert {d["kind"] for d in created.json()["documents"]} == {"opening"}
    assert StockDocument.objects.filter(kind="opening").count() == 3
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("5.50")
    assert balance(company.pk, spare.pk, flour.pk) == Decimal("2")
    assert balance(company.pk, warehouse.pk, sugar.pk) == Decimal("1.25")
    event = AuditEvent.objects.get(action="inventory.opening_imported")
    assert event.metadata["count"] == 3
    replay = client.post(path, body, format="json")
    assert replay.status_code == 200, replay.data
    assert [d["id"] for d in replay.json()["documents"]] == [
        d["id"] for d in created.json()["documents"]
    ]
    assert StockDocument.objects.filter(kind="opening").count() == 3
    assert AuditEvent.objects.filter(action="inventory.opening_imported").count() == 1
    changed = {**body, "rows": [{**body["rows"][0], "quantity": "6"}, *body["rows"][1:]]}
    assert client.post(path, changed, format="json").status_code == 409
    fewer = {**body, "rows": body["rows"][:2]}
    assert client.post(path, fewer, format="json").status_code == 409
    target = created.json()["documents"][0]
    reverse = client.post(
        prefix(company) + f"stock-documents/{target['id']}/reverse/",
        {"version": target["version"], "note": "Wrong count"},
        format="json",
    )
    assert reverse.status_code == 200, reverse.data
    assert StockDocument.objects.filter(kind="opening", reversed_at__isnull=False).count() == 1


def test_one_bad_row_writes_nothing_and_limits_apply(world):
    owner, company, item, warehouse, _, client = ordered(world)
    flour, sugar, spare = extras(owner, company)
    path = prefix(company) + "stock-corrections/opening/import/"
    rows = rows_for(warehouse, spare, flour, sugar)
    rows[2]["item_code"] = "MISSING"
    response = client.post(path, {"client_token": str(uuid4()), "rows": rows}, format="json")
    assert response.status_code == 400
    assert "Row 3" in response.json()["fields"]["rows"][0]
    assert not StockDocument.objects.exists()
    duplicate = {"client_token": str(uuid4()), "rows": [rows[0], dict(rows[0])]}
    assert client.post(path, duplicate, format="json").status_code == 400
    one = {"warehouse_code": "MAIN", "item_code": "PAPER", "quantity": "1"}
    many = {"client_token": str(uuid4()), "rows": [one] * 501}
    assert client.post(path, many, format="json").status_code == 400
    assert not StockDocument.objects.exists()
    oversized = "".join(f"MAIN,PAPER,{n}\n" for n in range(1, 502))
    csv = upload(client, prefix(company) + "stock-corrections/opening/csv/", HEADER + oversized)
    assert csv.status_code == 400


def test_valued_import_posts_value_journals_with_one_equity_account(world):
    state = configured(world)
    owner, company, item, warehouse, _, client, _, _ = state
    flour, sugar, spare = extras(owner, company)
    equity = save_account(
        owner,
        company.pk,
        {"code": "OPEN", "name": "Opening equity", "kind": "equity", "is_active": True},
    )
    path = prefix(company) + "stock-corrections/opening/import/"
    rows = rows_for(warehouse, spare, flour, sugar, with_value=True)
    rows[1]["value"] = "7.50"
    body = {"client_token": str(uuid4()), "rows": rows}
    assert client.post(path, body, format="json").status_code == 400
    body["equity_account_id"] = str(equity.pk)
    short = [{k: v for k, v in rows[0].items() if k != "value"}, *rows[1:]]
    assert client.post(path, {**body, "rows": short}, format="json").status_code == 400
    assert not StockDocument.objects.exists()
    created = client.post(path, body, format="json")
    assert created.status_code == 201, created.data
    postings = StockPosting.objects.filter(document__kind="opening")
    assert postings.count() == 3
    assert sorted(-net(p.journal, equity.pk) for p in postings) == [7.5, 10, 10]
    assert client.post(path, body, format="json").status_code == 200


def test_import_requires_the_opening_grant(world):
    owner, company, item, warehouse, _, client = ordered(world)
    flour, sugar, spare = extras(owner, company)
    _, member, *_ = world
    membership = Membership.objects.get(company=company, user=member)
    reader = save_role(owner, company.pk, "Stock reader", ["inventory.read", "catalog.read"])
    change_member(owner, company.pk, membership.pk, "member", reader.pk, True)
    client.force_login(member)
    path = prefix(company) + "stock-corrections/opening/"
    body = {"client_token": str(uuid4()), "rows": rows_for(warehouse, spare, flour, sugar)}
    assert client.post(path + "import/", body, format="json").status_code == 403
    assert client.get(path + "csv/").status_code == 403
    assert upload(client, path + "csv/", HEADER).status_code == 403
    assert not StockDocument.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_postgres_import_runs_as_the_restricted_runtime_role(world, runtime_role):
    owner, company, item, warehouse, _, _ = ordered(world)
    flour, sugar, spare = extras(owner, company)
    assert connection.vendor == "postgresql"
    rows = rows_for(warehouse, spare, flour, sugar)
    with runtime_role():
        assert runtime_role_is_safe()
        with tenant_scope(owner, company.tenant_id):
            posted, created = import_opening_stock(owner, company.pk, uuid4(), rows)
            assert created and len(posted) == 3
            assert StockDocument.objects.filter(kind="opening").count() == 3
