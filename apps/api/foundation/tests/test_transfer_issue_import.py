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
from purchasing.fulfillment import balance, save_warehouse
from purchasing.inventory_import import import_stock_sheet
from purchasing.models import StockDocument
from purchasing.stock_corrections import import_opening_stock
from sales.reservations import reserve
from sales.services import confirm

from .test_fulfillment import ordered
from .test_opening_stock_import import extras, rows_for
from .test_receivables import prefix
from .test_valuation import configured, net, receive

pytestmark = pytest.mark.django_db

TRANSFER_HEADER = "from_warehouse_code,to_warehouse_code,item_code,quantity\n"
ISSUE_HEADER = "warehouse_code,item_code,quantity\n"
TRANSFER = "stock-documents/transfer/"
ISSUE = "stock-documents/issue/"


def upload(client, path, text):
    file = SimpleUploadedFile("sheet.csv", text.encode("utf-8"), content_type="text/csv")
    return client.post(path, {"file": file}, format="multipart")


def seeded(world):
    """Opening stock: flour 5.50 MAIN, flour 2 SPARE, sugar 1.25 MAIN; empty THIRD warehouse."""
    owner, company, item, warehouse, _, client = ordered(world)
    flour, sugar, spare = extras(owner, company)
    import_opening_stock(owner, company.pk, uuid4(), rows_for(warehouse, spare, flour, sugar))
    third = save_warehouse(owner, company.pk, {"code": "THIRD", "name": "Third warehouse"})
    return owner, company, warehouse, client, flour, sugar, spare, third


def transfer_rows(*rows):
    return [
        {"from_warehouse_code": f, "to_warehouse_code": t, "item_code": i, "quantity": q}
        for f, t, i, q in rows
    ]


def issue_rows(*rows):
    return [{"warehouse_code": w, "item_code": i, "quantity": q} for w, i, q in rows]


def transfer_preview(client, company, rows):
    text = TRANSFER_HEADER + "".join(f"{f},{t},{i},{q}\n" for f, t, i, q in rows)
    return upload(client, prefix(company) + TRANSFER + "csv/", text)


def issue_preview(client, company, rows):
    text = ISSUE_HEADER + "".join(f"{w},{i},{q}\n" for w, i, q in rows)
    return upload(client, prefix(company) + ISSUE + "csv/", text)


def moved(company):
    return StockDocument.objects.filter(company=company, kind__in=["transfer", "issue"])


def test_template_and_preview_show_availability_and_errors_without_writing(world):
    owner, company, warehouse, client, flour, sugar, spare, third = seeded(world)
    template = client.get(prefix(company) + TRANSFER + "csv/")
    assert template.status_code == 200
    assert (
        template.content.decode().strip()
        == "from_warehouse_code,to_warehouse_code,item_code,quantity"
    )
    issue_template = client.get(prefix(company) + ISSUE + "csv/")
    assert issue_template.content.decode().strip() == "warehouse_code,item_code,quantity"
    text = (
        TRANSFER_HEADER
        + f"{warehouse.code.lower()},{spare.code.lower()},{flour.code.lower()},2\n"
        + f"NOWHERE,{spare.code},{flour.code},1\n"
        + f"{warehouse.code},NOWHERE,{flour.code},1\n"
        + f"{warehouse.code},{spare.code},MISSING,1\n"
        + f"{warehouse.code},{warehouse.code},{flour.code},1\n"
        + f"{warehouse.code},{spare.code},{sugar.code},1.255\n"
        + f"{warehouse.code},{spare.code},{sugar.code},0\n"
        + f"{warehouse.code},{spare.code},{sugar.code},x\n"
        + f"{warehouse.code},{spare.code},{flour.code},1\n"
        + f"{warehouse.code},{third.code},{flour.code},2\n"
        + f"{warehouse.code},{third.code},{sugar.code},2\n"
    )
    before = StockDocument.objects.count()
    response = upload(client, prefix(company) + TRANSFER + "csv/", text)
    assert response.status_code == 200, response.data
    data = response.json()
    assert data["rows"] == 11 and data["valid"] is False
    first = data["lines"][0]
    assert first["errors"] == [] and first["quantity"] == "2.000000"
    assert first["on_hand"] == "5.500000" and first["reserved"] == "0.000000"
    assert first["available"] == "5.500000"
    assert first["from_warehouse_code"] == warehouse.code
    by_line = {}
    for issue in data["issues"]:
        by_line.setdefault(issue["line"], []).append(issue["message"])
    assert "source warehouse" in by_line[3][0]
    assert "destination warehouse" in by_line[4][0]
    assert "item" in by_line[5][0]
    assert "two different warehouses" in by_line[6][0]
    assert "decimal places" in by_line[7][0]
    assert 8 in by_line and 9 in by_line
    assert "already appear" in by_line[10][0]
    assert 11 not in by_line
    assert "across the file" in by_line[12][0]
    assert 2 not in by_line
    assert StockDocument.objects.count() == before

    issues = issue_preview(
        client,
        company,
        [
            (warehouse.code, flour.code, "5.5"),
            (warehouse.code, flour.code, "1"),
            (third.code, flour.code, "1"),
            (spare.code, "MISSING", "1"),
        ],
    )
    assert issues.status_code == 200, issues.data
    lines = issues.json()["lines"]
    assert issues.json()["valid"] is False
    assert lines[0]["errors"] == [] and lines[0]["available"] == "5.500000"
    assert "already appear" in lines[1]["errors"][0]
    assert lines[2]["on_hand"] == "0.000000" and "only 0" in lines[2]["errors"][0]
    assert "item" in lines[3]["errors"][0]
    assert StockDocument.objects.count() == before


def test_transfer_import_posts_a_document_per_warehouse_pair(world):
    owner, company, warehouse, client, flour, sugar, spare, third = seeded(world)
    rows = transfer_rows(
        (warehouse.code, spare.code, flour.code, "2"),
        (warehouse.code, spare.code, sugar.code, "1.25"),
        (warehouse.code, third.code, flour.code, "3.5"),
        (spare.code, third.code, flour.code, "1"),
    )
    preview = transfer_preview(client, company, [tuple(row.values()) for row in rows]).json()
    assert preview["valid"] is True and len(preview["lines"]) == 4
    path = prefix(company) + TRANSFER + "import/"
    body = {
        "client_token": str(uuid4()),
        "reason": "Rebalance warehouses",
        "reference": "WO-17",
        "rows": [
            {**row, "from_warehouse_code": row["from_warehouse_code"].lower()} for row in rows
        ],
    }
    created = client.post(path, body, format="json")
    assert created.status_code == 201, created.data
    data = created.json()
    assert data["count"] == 3 and data["import_token"] == body["client_token"]
    assert {d["kind"] for d in data["documents"]} == {"transfer"}
    assert {d["reference"] for d in data["documents"]} == {"WO-17"}
    assert sorted(len(d["entries"]) for d in data["documents"]) == [2, 2, 4]
    stored = StockDocument.objects.filter(import_token=body["client_token"])
    assert stored.count() == 3
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("0")
    assert balance(company.pk, warehouse.pk, sugar.pk) == Decimal("0")
    assert balance(company.pk, spare.pk, flour.pk) == Decimal("3")
    assert balance(company.pk, spare.pk, sugar.pk) == Decimal("1.25")
    assert balance(company.pk, third.pk, flour.pk) == Decimal("4.5")
    event = AuditEvent.objects.get(action="inventory.transfers_imported")
    assert event.metadata["documents"] == 3 and event.metadata["rows"] == 4
    assert event.metadata["import_token"] == body["client_token"] and event.metadata["sheet"]
    replay = client.post(path, body, format="json")
    assert replay.status_code == 200, replay.data
    assert [d["id"] for d in replay.json()["documents"]] == [d["id"] for d in data["documents"]]
    assert moved(company).count() == 3
    assert AuditEvent.objects.filter(action="inventory.transfers_imported").count() == 1
    changed = {**body, "rows": [{**rows[0], "quantity": "1"}, *rows[1:]]}
    assert client.post(path, changed, format="json").status_code == 409
    assert client.post(path, {**body, "rows": rows[:3]}, format="json").status_code == 409
    assert client.post(path, {**body, "reason": "Other"}, format="json").status_code == 409
    assert client.post(path, {**body, "reference": "WO-18"}, format="json").status_code == 409
    other_kind = {
        "client_token": body["client_token"],
        "reason": "Rebalance warehouses",
        "reference": "WO-17",
        "rows": issue_rows((warehouse.code, flour.code, "1")),
    }
    assert (
        client.post(prefix(company) + ISSUE + "import/", other_kind, format="json").status_code
        == 409
    )
    target = next(d for d in data["documents"] if len(d["entries"]) == 4)
    reverse = client.post(
        prefix(company) + f"stock-documents/{target['id']}/reverse/",
        {"version": target["version"], "note": "Wrong sheet"},
        format="json",
    )
    assert reverse.status_code == 200, reverse.data
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("2")
    assert StockDocument.objects.filter(kind="transfer", reversed_at__isnull=False).count() == 1
    assert client.post(path, body, format="json").status_code == 200


def test_issue_import_posts_a_document_per_warehouse(world):
    owner, company, warehouse, client, flour, sugar, spare, third = seeded(world)
    rows = issue_rows(
        (warehouse.code, flour.code, "1.5"),
        (warehouse.code, sugar.code, "1.25"),
        (spare.code, flour.code, "2"),
    )
    path = prefix(company) + ISSUE + "import/"
    body = {
        "client_token": str(uuid4()),
        "reason": "Workshop consumption",
        "reference": "JOB-9",
        "rows": rows,
    }
    created = client.post(path, body, format="json")
    assert created.status_code == 201, created.data
    data = created.json()
    assert data["count"] == 2
    assert {d["kind"] for d in data["documents"]} == {"issue"}
    assert {d["reference"] for d in data["documents"]} == {"JOB-9"}
    assert sorted(len(d["entries"]) for d in data["documents"]) == [1, 2]
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("4")
    assert balance(company.pk, warehouse.pk, sugar.pk) == Decimal("0")
    assert balance(company.pk, spare.pk, flour.pk) == Decimal("0")
    event = AuditEvent.objects.get(action="inventory.issues_imported")
    assert event.metadata["documents"] == 2 and event.metadata["rows"] == 3
    replay = client.post(path, body, format="json")
    assert replay.status_code == 200
    assert [d["id"] for d in replay.json()["documents"]] == [d["id"] for d in data["documents"]]
    assert client.post(path, {**body, "reference": "JOB-10"}, format="json").status_code == 409
    omitted = {k: v for k, v in body.items() if k != "reference"}
    assert client.post(path, omitted, format="json").status_code == 409
    fresh = {
        **body,
        "client_token": str(uuid4()),
        "rows": issue_rows((warehouse.code, flour.code, "9")),
    }
    assert client.post(path, fresh, format="json").status_code == 400
    assert moved(company).count() == 2


def test_any_bad_row_or_overdraw_writes_nothing(world):
    owner, company, warehouse, client, flour, sugar, spare, third = seeded(world)
    path = prefix(company) + TRANSFER + "import/"
    token = str(uuid4())
    good = (warehouse.code, spare.code, flour.code, "1")
    cases = [
        transfer_rows(good, (warehouse.code, spare.code, "MISSING", "1")),
        transfer_rows(good, (warehouse.code, warehouse.code, sugar.code, "1")),
        transfer_rows(good, (warehouse.code, spare.code, sugar.code, "0.001")),
        transfer_rows(good, good),
        transfer_rows(good, (warehouse.code, third.code, flour.code, "5")),
        transfer_rows(good, ("NOWHERE", third.code, sugar.code, "1")),
    ]
    for rows in cases:
        response = client.post(
            path, {"client_token": token, "reason": "Move", "rows": rows}, format="json"
        )
        assert response.status_code == 400, response.data
        assert response.json()["fields"]["rows"][0].startswith("Row ")
    over = client.post(
        path,
        {
            "client_token": token,
            "reason": "Move",
            "rows": transfer_rows(
                (warehouse.code, spare.code, flour.code, "3"),
                (warehouse.code, third.code, flour.code, "3"),
            ),
        },
        format="json",
    )
    assert over.status_code == 400 and "Row 2" in over.json()["fields"]["rows"][0]
    many = {"client_token": token, "reason": "Move", "rows": [cases[0][0]] * 501}
    assert client.post(path, many, format="json").status_code == 400
    blank = {"client_token": token, "reason": " ", "rows": [cases[0][0]]}
    assert client.post(path, blank, format="json").status_code == 400
    assert not moved(company).exists()
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("5.50")
    assert not AuditEvent.objects.filter(action="inventory.transfers_imported").exists()


def test_reserved_stock_limits_preview_and_import(world):
    owner, company, warehouse, client, flour, sugar, spare, third = seeded(world)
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
    preview = transfer_preview(
        client,
        company,
        [
            (warehouse.code, spare.code, flour.code, "2.5"),
            (warehouse.code, third.code, flour.code, "1"),
        ],
    ).json()
    first, second = preview["lines"]
    assert first["on_hand"] == "5.500000" and first["reserved"] == "3.000000"
    assert first["available"] == "2.500000" and first["errors"] == []
    assert "reserved 3" in second["errors"][0] and preview["valid"] is False
    over = issue_preview(client, company, [(warehouse.code, flour.code, "3")]).json()
    assert over["valid"] is False and over["lines"][0]["available"] == "2.500000"
    body = {
        "client_token": str(uuid4()),
        "reason": "Move",
        "rows": issue_rows((warehouse.code, flour.code, "3")),
    }
    response = client.post(prefix(company) + ISSUE + "import/", body, format="json")
    assert response.status_code == 400 and "Row 1" in response.json()["fields"]["rows"][0]
    assert not moved(company).exists()
    ok = {**body, "rows": issue_rows((warehouse.code, flour.code, "2.5"))}
    assert client.post(prefix(company) + ISSUE + "import/", ok, format="json").status_code == 201
    assert balance(company.pk, warehouse.pk, flour.pk) == Decimal("3")


def test_large_sheets_split_into_documents_of_fifty_lines(world):
    owner, company, item, warehouse, _, client = ordered(world)
    spare = save_warehouse(owner, company.pk, {"code": "SPARE", "name": "Spare warehouse"})
    unit = Item.objects.get(pk=item.pk).base_unit
    codes = []
    for number in range(51):
        code = f"BULK{number:02d}"
        save_master(Item, owner, company.pk, {"code": code, "name": code, "base_unit_id": unit.pk})
        codes.append(code)
    import_opening_stock(
        owner,
        company.pk,
        uuid4(),
        [{"warehouse_code": warehouse.code, "item_code": code, "quantity": "2"} for code in codes],
    )
    rows = transfer_rows(*((warehouse.code, spare.code, code, "1") for code in codes))
    path = prefix(company) + TRANSFER + "import/"
    body = {"client_token": str(uuid4()), "reason": "Big move", "rows": rows}
    created = client.post(path, body, format="json")
    assert created.status_code == 201, created.data
    assert created.json()["count"] == 2
    assert sorted(len(d["entries"]) for d in created.json()["documents"]) == [2, 100]
    assert client.post(path, body, format="json").status_code == 200
    issued = {
        "client_token": str(uuid4()),
        "reason": "Big issue",
        "rows": issue_rows(*((spare.code, code, "1") for code in codes)),
    }
    done = client.post(prefix(company) + ISSUE + "import/", issued, format="json")
    assert done.status_code == 201, done.data
    assert sorted(len(d["entries"]) for d in done.json()["documents"]) == [1, 50]
    assert balance(company.pk, spare.pk, Item.objects.get(code=codes[0]).pk) == Decimal("0")


def test_valued_company_keeps_valuation_consistent(world):
    state = configured(world)
    owner, company, item, warehouse, _, client, mappings, _ = state
    receive(state, "2")
    other = save_warehouse(owner, company.pk, {"code": "OTHER", "name": "Other"})
    transfer = {
        "client_token": str(uuid4()),
        "reason": "Move",
        "rows": transfer_rows((warehouse.code, other.code, item.code, "1")),
    }
    done = client.post(prefix(company) + TRANSFER + "import/", transfer, format="json")
    assert done.status_code == 201, done.data
    posting = StockPosting.objects.get(document_id=done.json()["documents"][0]["id"])
    assert posting.journal_id is None
    assert sum(posting.entries.values_list("value_delta", flat=True)) == Decimal(0)
    issue = {
        "client_token": str(uuid4()),
        "reason": "Consume",
        "rows": issue_rows((other.code, item.code, "1")),
    }
    issued = client.post(prefix(company) + ISSUE + "import/", issue, format="json")
    assert issued.status_code == 201, issued.data
    cost = StockPosting.objects.get(document_id=issued.json()["documents"][0]["id"])
    carried = max(posting.entries.values_list("value_delta", flat=True))
    assert net(cost.journal, mappings["issue_account_id"]) == carried
    assert balance(company.pk, other.pk, item.pk) == Decimal("0")
    assert balance(company.pk, warehouse.pk, item.pk) == Decimal("1")
    assert client.post(prefix(company) + ISSUE + "import/", issue, format="json").status_code == 200
    assert StockPosting.objects.filter(document__kind__in=["transfer", "issue"]).count() == 2


def test_import_requires_the_matching_grants(world):
    owner, company, warehouse, client, flour, sugar, spare, third = seeded(world)
    _, member, *_ = world
    membership = Membership.objects.get(company=company, user=member)
    reader = save_role(owner, company.pk, "Stock reader", ["inventory.read", "catalog.read"])
    change_member(owner, company.pk, membership.pk, "member", reader.pk, True)
    client.force_login(member)
    transfer = {
        "client_token": str(uuid4()),
        "reason": "Move",
        "rows": transfer_rows((warehouse.code, spare.code, flour.code, "1")),
    }
    issue = {
        "client_token": str(uuid4()),
        "reason": "Use",
        "rows": issue_rows((warehouse.code, flour.code, "1")),
    }
    base = prefix(company)
    assert client.post(base + TRANSFER + "import/", transfer, format="json").status_code == 403
    assert client.post(base + ISSUE + "import/", issue, format="json").status_code == 403
    for kind in (TRANSFER, ISSUE):
        assert client.get(base + kind + "csv/").status_code == 403
    assert upload(client, base + TRANSFER + "csv/", TRANSFER_HEADER).status_code == 403
    assert upload(client, base + ISSUE + "csv/", ISSUE_HEADER).status_code == 403
    mover = save_role(
        owner, company.pk, "Stock mover", ["inventory.read", "catalog.read", "inventory.transfer"]
    )
    change_member(owner, company.pk, membership.pk, "member", mover.pk, True)
    assert client.get(base + TRANSFER + "csv/").status_code == 200
    assert client.get(base + ISSUE + "csv/").status_code == 403
    assert client.post(base + ISSUE + "import/", issue, format="json").status_code == 403
    assert not moved(company).exists()
    assert client.post(base + TRANSFER + "import/", transfer, format="json").status_code == 201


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
            token = uuid4()
            rows = transfer_rows((warehouse.code, spare.code, flour.code, "2"))
            posted, created = import_stock_sheet(
                owner, company.pk, "transfer", token, "Move", "", rows
            )
            assert created and len(posted) == 1
            assert balance(company.pk, spare.pk, flour.pk) == Decimal("4")
            replay = import_stock_sheet(owner, company.pk, "transfer", token, "Move", "", rows)
            assert replay[1] is False and len(replay[0]) == 1
            issued, made = import_stock_sheet(
                owner,
                company.pk,
                "issue",
                uuid4(),
                "Use",
                "JOB",
                issue_rows((spare.code, flour.code, "4")),
            )
            assert made and len(issued) == 1
            assert balance(company.pk, spare.pk, flour.pk) == Decimal("0")
