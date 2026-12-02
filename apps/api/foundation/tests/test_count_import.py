from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection

from accounting.models import StockPosting
from foundation.access import change_member, save_role
from foundation.models import AuditEvent, Membership
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import runtime_role_is_safe, tenant_scope
from masters.models import Item, Partner
from masters.services import save_master
from purchasing.fulfillment import balance
from purchasing.inventory import post_document
from purchasing.models import StockDocument
from purchasing.stock_corrections import (
    bucket_movements,
    import_count_sheet,
    import_opening_stock,
    movement_snapshot,
)
from sales.reservations import reserve
from sales.services import confirm

from .test_fulfillment import ordered
from .test_opening_stock_import import extras, rows_for
from .test_receivables import prefix
from .test_valuation import configured, net, receive

pytestmark = pytest.mark.django_db

HEADER = "warehouse_code,item_code,counted_quantity,value\n"


def upload(client, path, text):
    file = SimpleUploadedFile("count.csv", text.encode("utf-8"), content_type="text/csv")
    return client.post(path, {"file": file}, format="multipart")


def seeded(world):
    """Opening stock: flour 5.50 MAIN, flour 2 SPARE, sugar 1.25 MAIN."""
    owner, company, item, warehouse, _, client = ordered(world)
    flour, sugar, spare = extras(owner, company)
    import_opening_stock(owner, company.pk, uuid4(), rows_for(warehouse, spare, flour, sugar))
    return owner, company, item, warehouse, client, flour, sugar, spare


def sheet(client, company, rows):
    """Preview the rows and return import rows carrying each row's last movement id."""
    text = HEADER + "".join(f"{w},{i},{q},{v}\n" for w, i, q, v in rows)
    preview = upload(client, prefix(company) + "stock-corrections/count/csv/", text).json()
    return preview, [
        {
            "warehouse_code": line["warehouse_code"],
            "item_code": line["item_code"],
            "counted_quantity": line["counted"],
            "expected_movement_id": line["last_movement_id"],
            **({"value": line["value"]} if line["value"] else {}),
        }
        for line in preview["lines"]
    ]


def test_template_and_preview_show_differences_and_errors_without_writing(world):
    owner, company, item, warehouse, client, flour, sugar, spare = seeded(world)
    path = prefix(company) + "stock-corrections/count/csv/"
    template = client.get(path)
    assert template.status_code == 200
    assert template.content.decode().strip() == "warehouse_code,item_code,counted_quantity,value"
    before = StockDocument.objects.count()
    text = (
        HEADER
        + f"{warehouse.code.lower()},{flour.code.lower()},8,\n"
        + f"{spare.code},{flour.code},2,\n"
        + f"NOWHERE,{flour.code},1,\n"
        + f"{warehouse.code},MISSING,1,\n"
        + f"{warehouse.code},{sugar.code},1.255,\n"
        + f"{warehouse.code},{sugar.code},0.5,\n"
        + f"{spare.code},{sugar.code},-1,\n"
        + f"{spare.code},{sugar.code},x,\n"
    )
    response = upload(client, path, text)
    assert response.status_code == 200, response.data
    data = response.json()
    assert data["rows"] == 8 and data["valid"] is False and data["valuation_active"] is False
    assert data["changes"] == 1 and data["unchanged"] == 1
    first, same = data["lines"][0], data["lines"][1]
    assert first["on_hand"] == "5.500000" and first["reserved"] == "0.000000"
    assert first["counted"] == "8.000000" and first["difference"] == "2.500000"
    assert first["no_change"] is False and first["errors"] == [] and first["last_movement_id"]
    assert same["difference"] == "0.000000" and same["no_change"] is True
    assert same["errors"] == []
    by_line = {}
    for issue in data["issues"]:
        by_line.setdefault(issue["line"], []).append(issue["message"])
    assert "warehouse" in by_line[4][0]
    assert "item" in by_line[5][0]
    assert "decimal places" in by_line[6][0]
    assert "already appear" in by_line[7][0]
    assert 8 in by_line and 9 in by_line
    assert 2 not in by_line and 3 not in by_line
    assert StockDocument.objects.count() == before
    assert not StockDocument.objects.filter(kind="count").exists()


def test_import_posts_one_count_per_warehouse_and_skips_unchanged_rows(world):
    owner, company, item, warehouse, client, flour, sugar, spare = seeded(world)
    preview, rows = sheet(
        client,
        company,
        [
            (warehouse.code, flour.code, "7", ""),
            (warehouse.code, sugar.code, "0.25", ""),
            (spare.code, flour.code, "2", ""),
            (spare.code, sugar.code, "3", ""),
        ],
    )
    assert preview["valid"] is True and preview["changes"] == 3 and preview["unchanged"] == 1
    path = prefix(company) + "stock-corrections/count/import/"
    body = {"client_token": str(uuid4()), "reason": "Annual count", "rows": rows}
    created = client.post(path, body, format="json")
    assert created.status_code == 201, created.data
    data = created.json()
    assert data["count"] == 2 and data["rows_posted"] == 3 and data["rows_skipped"] == 1
    assert {d["kind"] for d in data["documents"]} == {"count"}
    assert sorted(len(d["entries"]) for d in data["documents"]) == [1, 2]
    assert (
        StockDocument.objects.filter(kind="count", import_token=body["client_token"]).count() == 2
    )
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("7")
    assert balance(company.pk, warehouse.pk, sugar.pk) == Decimal("0.25")
    assert balance(company.pk, spare.pk, flour.pk) == Decimal("2")
    assert balance(company.pk, spare.pk, sugar.pk) == Decimal("3")
    event = AuditEvent.objects.get(action="inventory.count_imported")
    assert event.metadata["documents"] == 2
    assert event.metadata["rows_posted"] == 3 and event.metadata["rows_skipped"] == 1
    assert event.metadata["import_token"] == body["client_token"]
    replay = client.post(path, body, format="json")
    assert replay.status_code == 200, replay.data
    assert [d["id"] for d in replay.json()["documents"]] == [d["id"] for d in data["documents"]]
    assert replay.json()["rows_posted"] == 3 and replay.json()["rows_skipped"] == 1
    assert StockDocument.objects.filter(kind="count").count() == 2
    assert AuditEvent.objects.filter(action="inventory.count_imported").count() == 1
    changed = {**body, "rows": [{**rows[0], "counted_quantity": "9"}, *rows[1:]]}
    assert client.post(path, changed, format="json").status_code == 409
    assert client.post(path, {**body, "rows": rows[:3]}, format="json").status_code == 409
    assert client.post(path, {**body, "reason": "Other"}, format="json").status_code == 409
    target = next(d for d in data["documents"] if len(d["entries"]) == 2)
    reverse = client.post(
        prefix(company) + f"stock-documents/{target['id']}/reverse/",
        {"version": target["version"], "note": "Wrong sheet"},
        format="json",
    )
    assert reverse.status_code == 200, reverse.data
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("5.50")
    assert balance(company.pk, warehouse.pk, sugar.pk) == Decimal("1.25")
    assert StockDocument.objects.filter(kind="count", reversed_at__isnull=False).count() == 1


def test_sheet_with_only_unchanged_rows_posts_nothing(world):
    owner, company, item, warehouse, client, flour, sugar, spare = seeded(world)
    _, rows = sheet(client, company, [(warehouse.code, flour.code, "5.5", "")])
    path = prefix(company) + "stock-corrections/count/import/"
    response = client.post(
        path, {"client_token": str(uuid4()), "reason": "Checked", "rows": rows}, format="json"
    )
    assert response.status_code == 200, response.data
    assert response.json()["count"] == 0 and response.json()["rows_skipped"] == 1
    assert not StockDocument.objects.filter(kind="count").exists()
    assert not AuditEvent.objects.filter(action="inventory.count_imported").exists()


def test_stale_sheet_or_bad_row_writes_nothing(world):
    owner, company, item, warehouse, client, flour, sugar, spare = seeded(world)
    _, rows = sheet(
        client,
        company,
        [(warehouse.code, flour.code, "7", ""), (spare.code, flour.code, "1", "")],
    )
    post_document(
        owner,
        company.pk,
        "issue",
        uuid4(),
        [{"item_id": flour.pk, "quantity": "1"}],
        "Withdraw stock",
        source_warehouse_id=spare.pk,
    )
    path = prefix(company) + "stock-corrections/count/import/"
    body = {"client_token": str(uuid4()), "reason": "Count", "rows": rows}
    stale = client.post(path, body, format="json")
    assert stale.status_code == 400
    assert "Row 2" in stale.json()["fields"]["rows"][0]
    assert not StockDocument.objects.filter(kind="count").exists()
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("5.50")
    bad = [{**rows[0], "item_code": "MISSING"}, rows[1]]
    response = client.post(path, {**body, "rows": bad}, format="json")
    assert response.status_code == 400
    assert "Row 1" in response.json()["fields"]["rows"][0]
    assert not StockDocument.objects.filter(kind="count").exists()
    many = {**body, "rows": [rows[0]] * 501}
    assert client.post(path, many, format="json").status_code == 400
    missing = {**body, "rows": [{k: v for k, v in rows[0].items() if k != "expected_movement_id"}]}
    assert client.post(path, missing, format="json").status_code == 400


def test_counting_below_reserved_stock_matches_the_single_command(world):
    owner, company, item, warehouse, client, flour, sugar, spare = seeded(world)
    revision = current_revision(company)
    publish_revision(
        owner,
        company.pk,
        create_draft(
            owner,
            company.pk,
            {**revision.payload, "modules": [*revision.payload["modules"], "sales"]},
            revision.version,
        ).pk,
    )
    buyer = save_master(
        Partner, owner, company.pk, {"code": "BUY", "name": "Buyer", "is_customer": True}
    )
    order, _ = confirm(
        owner,
        company.pk,
        buyer.pk,
        uuid4(),
        [{"item_id": flour.pk, "quantity": "3", "unit_price": "4"}],
    )
    reserve(owner, company.pk, order.pk, order.lines.get().pk, warehouse.pk, "3", uuid4())
    preview, rows = sheet(
        client,
        company,
        [(warehouse.code, flour.code, "2", ""), (spare.code, flour.code, "1", "")],
    )
    assert preview["valid"] is False
    below = preview["lines"][0]
    assert below["reserved"] == "3.000000" and "reserved" in below["errors"][0]
    path = prefix(company) + "stock-corrections/count/import/"
    body = {"client_token": str(uuid4()), "reason": "Count", "rows": rows}
    response = client.post(path, body, format="json")
    assert response.status_code == 400 and "Row 1" in response.json()["fields"]["rows"][0]
    assert not StockDocument.objects.filter(kind="count").exists()
    ok, rows = sheet(client, company, [(warehouse.code, flour.code, "3", "")])
    assert ok["valid"] is True
    done = client.post(path, {**body, "client_token": str(uuid4()), "rows": rows}, format="json")
    assert done.status_code == 201, done.data
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("3")


def test_valued_import_posts_journals_and_requires_cost_for_empty_buckets(world):
    state = configured(world)
    owner, company, item, warehouse, _, client, mappings, _ = state
    receive(state, "2")
    flour, sugar, spare = extras(owner, company)
    path = prefix(company) + "stock-corrections/count/"
    rows = [
        (warehouse.code, item.code, "1", ""),
        (warehouse.code, flour.code, "4", ""),
    ]
    preview, sent = sheet(client, company, rows)
    assert preview["valuation_active"] is True and preview["valid"] is False
    needed = preview["lines"][1]
    assert needed["value_required"] is True and "total value" in needed["errors"][0]
    assert preview["lines"][0]["errors"] == [] and preview["lines"][0]["value_required"] is False
    wrong = [(warehouse.code, item.code, "1", "5"), (warehouse.code, flour.code, "4", "9.5")]
    wrong_preview, _ = sheet(client, company, wrong)
    assert "only allowed" in wrong_preview["lines"][0]["errors"][0]
    good, sent = sheet(
        client,
        company,
        [(warehouse.code, item.code, "1", ""), (warehouse.code, flour.code, "4", "9.5")],
    )
    assert good["valid"] is True and good["lines"][1]["value"] == "9.50"
    body = {"client_token": str(uuid4()), "reason": "Annual count", "rows": sent}
    created = client.post(path + "import/", body, format="json")
    assert created.status_code == 201, created.data
    assert created.json()["count"] == 1 and created.json()["rows_posted"] == 2
    postings = StockPosting.objects.filter(document__kind="count")
    assert postings.count() == 1
    assert balance(company.pk, warehouse.pk, item.pk) == Decimal("1")
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("4")
    journal = postings.get().journal
    assert net(journal, mappings["inventory_account_id"]) == Decimal("-2.85")
    assert client.post(path + "import/", body, format="json").status_code == 200


def test_large_sheets_split_into_documents_of_fifty_lines(world):
    owner, company, item, warehouse, _, client = ordered(world)
    unit = Item.objects.get(pk=item.pk).base_unit
    codes = []
    for number in range(51):
        code = f"BULK{number:02d}"
        save_master(Item, owner, company.pk, {"code": code, "name": code, "base_unit_id": unit.pk})
        codes.append(code)
    rows = [
        {
            "warehouse_code": warehouse.code,
            "item_code": code,
            "counted_quantity": "1",
            "expected_movement_id": None,
        }
        for code in codes
    ]
    path = prefix(company) + "stock-corrections/count/import/"
    body = {"client_token": str(uuid4()), "reason": "Big count", "rows": rows}
    created = client.post(path, body, format="json")
    assert created.status_code == 201, created.data
    assert created.json()["count"] == 2 and created.json()["rows_posted"] == 51
    assert sorted(len(d["entries"]) for d in created.json()["documents"]) == [1, 50]
    assert client.post(path, body, format="json").status_code == 200


def test_import_requires_the_count_grant(world):
    owner, company, item, warehouse, client, flour, sugar, spare = seeded(world)
    _, rows = sheet(client, company, [(warehouse.code, flour.code, "7", "")])
    _, member, *_ = world
    membership = Membership.objects.get(company=company, user=member)
    reader = save_role(owner, company.pk, "Stock reader", ["inventory.read", "catalog.read"])
    change_member(owner, company.pk, membership.pk, "member", reader.pk, True)
    client.force_login(member)
    path = prefix(company) + "stock-corrections/count/"
    body = {"client_token": str(uuid4()), "reason": "Count", "rows": rows}
    assert client.post(path + "import/", body, format="json").status_code == 403
    assert client.get(path + "csv/").status_code == 403
    assert upload(client, path + "csv/", HEADER).status_code == 403
    assert not StockDocument.objects.filter(kind="count").exists()


@pytest.mark.django_db(transaction=True)
def test_postgres_import_runs_as_the_restricted_runtime_role(world, runtime_role):
    owner, company, item, warehouse, _, _ = ordered(world)
    flour, sugar, spare = extras(owner, company)
    assert connection.vendor == "postgresql"
    with runtime_role():
        assert runtime_role_is_safe()
        with tenant_scope(owner, company.tenant_id):
            import_opening_stock(
                owner, company.pk, uuid4(), rows_for(warehouse, spare, flour, sugar)
            )
            rows = [
                {
                    "warehouse_code": warehouse.code,
                    "item_code": flour.code,
                    "counted_quantity": "7",
                    "expected_movement_id": None,
                },
            ]
            last, _ = movement_snapshot(bucket_movements(company.pk, warehouse.pk, flour.pk))
            rows[0]["expected_movement_id"] = last
            token = uuid4()
            posted, created, done, skipped = import_count_sheet(
                owner, company.pk, token, "Count", rows
            )
            assert created and len(posted) == 1 and done == 1 and skipped == 0
            assert StockDocument.objects.filter(kind="count").count() == 1
            replay = import_count_sheet(owner, company.pk, token, "Count", rows)
            assert replay[1] is False and len(replay[0]) == 1
