import uuid
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection

from foundation.access import change_member, save_role
from foundation.models import AuditEvent, Membership
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import runtime_role_is_safe, tenant_scope
from masters.models import Item, Partner, Unit
from masters.services import save_master
from sales.imports import import_sales_order
from sales.models import SalesOrder, SalesOrderLine
from sales.services import SalesConflict, fulfill

from .test_sales import configured, url

pytestmark = pytest.mark.django_db

HEADER = "item_code,quantity,unit_price\n"


def upload(client, path, text, **fields):
    file = SimpleUploadedFile("rows.csv", text.encode("utf-8"), content_type="text/csv")
    return client.post(path, {"file": file, **fields}, format="multipart")


def with_weight_item(owner, company):
    unit = save_master(
        Unit, owner, company.pk, {"code": "KG", "name": "Kilogram", "decimal_places": 3}
    )
    return save_master(
        Item, owner, company.pk, {"code": "FLOUR", "name": "Flour", "base_unit_id": unit.pk}
    )


def body(customer, lines, **extra):
    return {
        "client_token": str(uuid.uuid4()),
        "customer_id": str(customer.pk),
        "lines": lines,
        **extra,
    }


def test_template_and_preview_report_each_row_without_writing(world):
    owner, requester, company, item, customer, client, _ = configured(world)
    with_weight_item(owner, company)
    client.force_login(owner)
    path = url(company, "csv/")
    template = client.get(path)
    assert template.status_code == 200
    assert template.content.decode().strip() == "item_code,quantity,unit_price"
    text = (
        HEADER
        + "paper,2,1.5\n"
        + "PAPER,3,1\n"
        + "NOPE,1,1\n"
        + "FLOUR,1.2345,1\n"
        + "FLOUR,0,1\n"
        + "FLOUR,abc,1\n"
        + "FLOUR,1,-1\n"
        + "FLOUR,1,1.00001\n"
        + "FLOUR,1,abc\n"
    )
    response = upload(client, path, text, customer_id=str(customer.pk))
    assert response.status_code == 200, response.data
    data = response.json()
    assert data["rows"] == 9 and data["valid"] is False and data["currency"] == company.currency
    errors = {row["line"]: row["errors"] for row in data["lines"]}
    assert errors[2] == []
    assert errors[3] == ["This item already appears earlier in the file."]
    assert errors[4] == ["Use an active item code with an active unit from this company."]
    assert errors[5] == ["FLOUR allows 3 decimal places."]
    assert errors[6] and errors[7] and errors[8] and errors[9] and errors[10]
    first = data["lines"][0]
    assert first["item_name"] == "Paper" and first["unit_code"] == "EA"
    assert first["unit_price"] == "1.5" and first["amount"] == "3.0000"
    assert Decimal(data["total"]) == Decimal("3.0000")
    assert not SalesOrder.objects.exists()
    assert not AuditEvent.objects.filter(action__startswith="sales.order").exists()


def test_preview_totals_header_and_file_issues(world):
    owner, requester, company, item, customer, client, values = configured(world)
    client.force_login(owner)
    path = url(company, "csv/")
    ok = upload(client, path, HEADER + "PAPER,3,0.1234\nPAPER2,1,1\n", customer_id=str(customer.pk))
    assert ok.status_code == 200
    assert ok.json()["total"] == "0.3702" and ok.json()["valid"] is False
    good = upload(client, path, HEADER + "PAPER,3,0.1234\n", customer_id=str(customer.pk))
    assert good.json()["valid"] is True and good.json()["header_errors"] == []
    assert (
        upload(client, path, "code,qty\nPAPER,1\n", customer_id=str(customer.pk)).status_code == 400
    )
    many = HEADER + "".join(f"PAPER,{n},1\n" for n in range(1, 52))
    assert upload(client, path, many, customer_id=str(customer.pk)).status_code == 400
    assert upload(client, path, HEADER + "PAPER,1,1\n").status_code == 400
    unknown = upload(client, path, HEADER + "PAPER,1,1\n", customer_id=str(uuid.uuid4()))
    assert unknown.json()["header_errors"] == ["Select an active customer in this company."]
    supplier_only = save_master(
        Partner, owner, company.pk, {"code": "SUP", "name": "Supplier", "is_supplier": True}
    )
    wrong = upload(client, path, HEADER + "PAPER,1,1\n", customer_id=str(supplier_only.pk))
    assert wrong.json()["valid"] is False
    assert client.post(url(company), values, format="json").status_code == 201
    taken = upload(
        client,
        path,
        HEADER + "PAPER,1,1\n",
        customer_id=str(customer.pk),
        reference="buyer-001",
    )
    assert taken.json()["header_errors"] == [
        "An active order already uses this customer reference."
    ]


def test_import_creates_confirmed_order_replays_and_rejects_changes(world):
    owner, requester, company, item, customer, client, _ = configured(world)
    flour = with_weight_item(owner, company)
    client.force_login(owner)
    path = url(company, "import/")
    payload = body(
        customer,
        [
            {"item_code": "paper", "quantity": "2", "unit_price": "1.5"},
            {"item_code": "FLOUR", "quantity": "1.250", "unit_price": "0.3333"},
        ],
        reference="po-77",
        note="Imported",
    )
    response = client.post(path, payload, format="json")
    assert response.status_code == 201, response.data
    data = response.json()
    assert data["status"] == "confirmed" and data["reference"] == "PO-77"
    assert data["total"] == "3.4166" and data["number"].endswith("-000001")
    lines = list(SalesOrderLine.objects.order_by("position"))
    assert [(line.item_id, str(line.quantity), str(line.unit_price)) for line in lines] == [
        (item.pk, "2.000000", "1.5000"),
        (flour.pk, "1.250000", "0.3333"),
    ]
    assert lines[0].snapshot["item_code"] == "PAPER"
    again = client.post(path, payload, format="json")
    assert again.status_code == 200 and again.json()["id"] == data["id"]
    assert SalesOrder.objects.count() == 1
    changed = {**payload, "lines": [{"item_code": "PAPER", "quantity": "5", "unit_price": "1"}]}
    assert client.post(path, changed, format="json").status_code == 409
    # replay still works after the item is archived
    save_master(
        Item, owner, company.pk, {"is_active": False}, record_id=item.pk, expected_version=1
    )
    assert client.post(path, payload, format="json").status_code == 200
    assert SalesOrder.objects.count() == 1


def test_import_matches_the_ordinary_confirm_command(world):
    owner, requester, company, item, customer, client, values = configured(world)
    client.force_login(owner)
    normal = client.post(url(company), values, format="json")
    assert normal.status_code == 201
    imported = client.post(
        url(company, "import/"),
        {
            "client_token": values["client_token"],
            "customer_id": values["customer_id"],
            "reference": values["reference"],
            "lines": [{"item_code": "Paper", "quantity": "3", "unit_price": "0.1234"}],
        },
        format="json",
    )
    assert imported.status_code == 200 and imported.json()["id"] == normal.json()["id"]


def test_import_row_errors_return_numbered_messages_and_write_nothing(world):
    owner, requester, company, item, customer, client, _ = configured(world)
    with_weight_item(owner, company)
    client.force_login(owner)
    response = client.post(
        url(company, "import/"),
        body(
            customer,
            [
                {"item_code": "PAPER", "quantity": "1", "unit_price": "1"},
                {"item_code": "paper", "quantity": "1", "unit_price": "1"},
                {"item_code": "NOPE", "quantity": "1", "unit_price": "1"},
                {"item_code": "FLOUR", "quantity": "0.0001", "unit_price": "1"},
                {"item_code": "FLOUR", "quantity": "-1", "unit_price": "1"},
                {"item_code": "PAPER", "quantity": "1", "unit_price": "-2"},
                {"item_code": "PAPER", "quantity": "1", "unit_price": "1.00001"},
            ],
        ),
        format="json",
    )
    assert response.status_code == 400
    messages = response.json()["fields"]["rows"]
    assert messages[0].startswith("Row 2: This item already")
    assert any(m.startswith("Row 3:") for m in messages)
    assert any(m.startswith("Row 4: FLOUR allows 3") for m in messages)
    assert any(m.startswith("Row 5:") for m in messages)
    assert any(m.startswith("Row 7: Enter a price") for m in messages)
    assert not SalesOrder.objects.exists()


def test_import_rejects_header_problems_too_many_lines_and_missing_grants(world):
    owner, requester, company, item, customer, client, _ = configured(world)
    client.force_login(owner)
    path = url(company, "import/")
    line = {"item_code": "PAPER", "quantity": "1", "unit_price": "1"}
    assert client.post(path, body(customer, [line] * 51), format="json").status_code == 400
    assert client.post(path, body(customer, []), format="json").status_code == 400
    ghost = {**body(customer, [line]), "customer_id": str(uuid.uuid4())}
    assert client.post(path, ghost, format="json").status_code == 404
    one = body(customer, [line])
    member = Membership.objects.get(company=company, user=requester)
    for number, permissions in enumerate(
        (
            ["sales.read", "sales.order", "catalog.read"],
            ["sales.read", "sales.order", "partners.read"],
            ["sales.order", "catalog.read", "partners.read"],
            ["sales.read", "catalog.read", "partners.read"],
        )
    ):
        role = save_role(owner, company.pk, "Seller " + str(number), permissions)
        change_member(owner, company.pk, member.pk, "member", role.pk, True)
        client.force_login(requester)
        assert client.post(path, one, format="json").status_code == 403
        template = client.get(url(company, "csv/"))
        assert template.status_code == (
            200 if {"sales.order", "sales.read"} <= set(permissions) else 403
        )
        assert (
            upload(
                client, url(company, "csv/"), HEADER + "PAPER,1,1\n", customer_id=str(customer.pk)
            ).status_code
            == 403
        )
    assert not SalesOrder.objects.exists()


def test_disabled_module_blocks_import_and_preview(world):
    owner, requester, company, item, customer, client, _ = configured(world)
    revision = current_revision(company)
    payload = {**revision.payload, "modules": []}
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    client.force_login(owner)
    one = body(customer, [{"item_code": "PAPER", "quantity": "1", "unit_price": "1"}])
    assert client.post(url(company, "import/"), one, format="json").status_code == 403
    assert (
        upload(
            client, url(company, "csv/"), HEADER + "PAPER,1,1\n", customer_id=str(customer.pk)
        ).status_code
        == 403
    )
    assert not SalesOrder.objects.exists()


def test_imported_order_can_be_fulfilled_normally(world):
    owner, requester, company, item, customer, client, _ = configured(world)
    save_master(
        Item,
        owner,
        company.pk,
        {"code": "LABOR", "name": "Labor", "kind": "service", "base_unit_id": item.base_unit_id},
    )
    client.force_login(owner)
    created = client.post(
        url(company, "import/"),
        body(customer, [{"item_code": "labor", "quantity": "2", "unit_price": "10"}]),
        format="json",
    ).json()
    order = SalesOrder.objects.get(pk=created["id"])
    line = order.lines.get()
    done, _ = fulfill(
        owner,
        company.pk,
        order.pk,
        order.version,
        uuid.uuid4(),
        [{"order_line_id": str(line.pk), "quantity": "2"}],
    )
    assert done.lines.get().quantity == Decimal("2")


@pytest.mark.django_db(transaction=True)
def test_postgres_import_runs_as_the_restricted_runtime_role(world, runtime_role):
    owner, requester, company, item, customer, client, _ = configured(world)
    assert connection.vendor == "postgresql"
    lines = [{"item_code": "paper", "quantity": "3", "unit_price": "0.1234"}]
    header = {"customer_id": customer.pk, "reference": "Runtime"}
    token = uuid.uuid4()
    with runtime_role():
        assert runtime_role_is_safe()
        with tenant_scope(owner, company.tenant_id):
            order, created = import_sales_order(owner, company.pk, token, header, lines)
            assert created and order.status == "confirmed" and order.lines.count() == 1
            again, created = import_sales_order(owner, company.pk, token, header, lines)
            assert not created and again.pk == order.pk
            with pytest.raises(SalesConflict):
                import_sales_order(
                    owner, company.pk, token, {**header, "reference": "Other"}, lines
                )
