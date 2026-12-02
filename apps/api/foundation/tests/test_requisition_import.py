import uuid

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection

from foundation.access import change_member, save_role
from foundation.configuration import default_configuration
from foundation.models import AuditEvent, Membership
from foundation.services import create_draft, publish_revision
from foundation.tenancy import runtime_role_is_safe, tenant_scope
from masters.models import Item, Partner, Unit
from masters.services import save_master
from purchasing.imports import import_requisition
from purchasing.models import Requisition, RequisitionLine
from purchasing.services import RequisitionConflict, submit_requisition

from .test_purchasing import setup, url

pytestmark = pytest.mark.django_db

HEADER = "item_code,quantity,note\n"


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


def body(lines, **extra):
    return {
        "client_token": str(uuid.uuid4()),
        "title": "Imported supplies",
        "lines": lines,
        **extra,
    }


def test_template_and_preview_report_each_row_without_writing(world):
    owner, requester, company, item, client = setup(world)
    with_weight_item(owner, company)
    client.force_login(requester)
    path = url(company, "csv/")
    template = client.get(path)
    assert template.status_code == 200
    assert template.content.decode().strip() == "item_code,quantity,note"
    text = (
        HEADER
        + "paper,2,Reams\n"
        + "PAPER,3,Again\n"
        + "NOPE,1,\n"
        + "FLOUR,1.2345,\n"
        + "FLOUR,0,\n"
        + "FLOUR,abc,\n"
        + f"FLOUR,1.5,{'N' * 501}\n"
    )
    response = upload(client, path, text)
    assert response.status_code == 200, response.data
    data = response.json()
    assert data["rows"] == 7 and data["valid"] is False
    errors = {row["line"]: row["errors"] for row in data["lines"]}
    assert errors[2] == []
    assert errors[3] == ["This item already appears earlier in the file."]
    assert errors[4] == ["Use an active item code with an active unit from this company."]
    assert errors[5] == ["FLOUR allows 3 decimal places."]
    assert errors[6] and errors[7]
    assert any(i["line"] == 8 and i["message"].startswith("note") for i in data["issues"])
    assert data["lines"][0]["item_name"] == "Paper" and data["lines"][0]["unit_code"] == "EA"
    assert not Requisition.objects.exists()
    assert not AuditEvent.objects.filter(action__startswith="purchasing.requisition").exists()


def test_preview_header_and_file_issues(world):
    owner, requester, company, item, client = setup(world)
    client.force_login(requester)
    path = url(company, "csv/")
    bad_header = upload(client, path, "code,qty\nPAPER,1\n")
    assert bad_header.status_code == 400
    many = HEADER + "".join(f"PAPER,{n}\n" for n in range(1, 52))
    assert upload(client, path, many).status_code == 400
    # supplier and work reference selectors need their own grants
    response = upload(client, path, HEADER + "PAPER,1,\n", supplier_id=str(uuid.uuid4()))
    assert response.status_code == 403
    role = save_role(
        owner,
        company.pk,
        "Buyer",
        ["purchasing.read", "purchasing.create", "catalog.read", "partners.read"],
    )
    member = Membership.objects.get(company=company, user=requester)
    change_member(owner, company.pk, member.pk, "member", role.pk, True)
    response = upload(client, path, HEADER + "PAPER,1,\n", supplier_id=str(uuid.uuid4()))
    assert response.status_code == 200
    assert response.json()["valid"] is False
    assert response.json()["header_errors"] == ["Select an active supplier in this company."]
    supplier = save_master(
        Partner, owner, company.pk, {"code": "SUP", "name": "Supplier", "is_supplier": True}
    )
    ok = upload(client, path, HEADER + "PAPER,1,\n", supplier_id=str(supplier.pk))
    assert ok.json()["valid"] is True and ok.json()["header_errors"] == []


def test_import_creates_one_draft_replays_and_rejects_changes(world):
    owner, requester, company, item, client = setup(world)
    flour = with_weight_item(owner, company)
    supplier = save_master(
        Partner, owner, company.pk, {"code": "SUP", "name": "Supplier", "is_supplier": True}
    )
    role = save_role(
        owner,
        company.pk,
        "Buyer",
        ["purchasing.read", "purchasing.create", "catalog.read", "partners.read"],
    )
    member = Membership.objects.get(company=company, user=requester)
    change_member(owner, company.pk, member.pk, "member", role.pk, True)
    client.force_login(requester)
    path = url(company, "import/")
    payload = body(
        [
            {"item_code": "paper", "quantity": "2", "note": "Reams"},
            {"item_code": "FLOUR", "quantity": "1.250"},
        ],
        needed_by="2026-12-31",
        supplier_id=str(supplier.pk),
    )
    response = client.post(path, payload, format="json")
    assert response.status_code == 201, response.data
    data = response.json()
    assert data["status"] == "draft" and data["supplier_id"] == str(supplier.pk)
    assert [line["item_code"] for line in data["lines"]] == ["PAPER", "FLOUR"]
    lines = list(RequisitionLine.objects.order_by("position"))
    assert [(line.item_id, str(line.quantity)) for line in lines] == [
        (item.pk, "2.000000"),
        (flour.pk, "1.250000"),
    ]
    assert lines[0].note == "Reams"
    again = client.post(path, payload, format="json")
    assert again.status_code == 200 and again.json()["id"] == data["id"]
    assert Requisition.objects.count() == 1
    changed = {**payload, "lines": [{"item_code": "PAPER", "quantity": "5"}]}
    assert client.post(path, changed, format="json").status_code == 409
    # replay still works after the item is archived
    save_master(
        Item, owner, company.pk, {"is_active": False}, record_id=item.pk, expected_version=1
    )
    assert client.post(path, payload, format="json").status_code == 200
    assert Requisition.objects.count() == 1


def test_import_row_errors_return_numbered_messages_and_write_nothing(world):
    owner, requester, company, item, client = setup(world)
    with_weight_item(owner, company)
    client.force_login(requester)
    path = url(company, "import/")
    response = client.post(
        path,
        body(
            [
                {"item_code": "PAPER", "quantity": "1"},
                {"item_code": "paper", "quantity": "1"},
                {"item_code": "NOPE", "quantity": "1"},
                {"item_code": "FLOUR", "quantity": "0.0001"},
                {"item_code": "PAPER", "quantity": "-1"},
            ]
        ),
        format="json",
    )
    assert response.status_code == 400
    messages = response.json()["fields"]["rows"]
    assert messages[0].startswith("Row 2: This item already")
    assert any(m.startswith("Row 3:") for m in messages)
    assert any(m.startswith("Row 4: FLOUR allows 3") for m in messages)
    assert any(m.startswith("Row 5:") for m in messages)
    assert not Requisition.objects.exists()


def test_import_rejects_too_many_lines_and_missing_grants(world):
    owner, requester, company, item, client = setup(world)
    client.force_login(requester)
    path = url(company, "import/")
    lines = [{"item_code": "PAPER", "quantity": "1"}] * 51
    assert client.post(path, body(lines), format="json").status_code == 400
    assert client.post(path, body([]), format="json").status_code == 400
    one = body([{"item_code": "PAPER", "quantity": "1"}])
    role = save_role(owner, company.pk, "Reader", ["purchasing.read", "purchasing.create"])
    member = Membership.objects.get(company=company, user=requester)
    change_member(owner, company.pk, member.pk, "member", role.pk, True)
    assert client.post(path, one, format="json").status_code == 403
    role = save_role(owner, company.pk, "Viewer", ["purchasing.read", "catalog.read"])
    change_member(owner, company.pk, member.pk, "member", role.pk, True)
    assert client.post(path, one, format="json").status_code == 403
    assert client.get(url(company, "csv/")).status_code == 403
    assert upload(client, url(company, "csv/"), HEADER + "PAPER,1,\n").status_code == 403
    assert not Requisition.objects.exists()


def test_disabled_module_blocks_import_and_preview(world):
    owner, requester, company, item, client = setup(world)
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, default_configuration(), 2).pk
    )
    client.force_login(requester)
    one = body([{"item_code": "PAPER", "quantity": "1"}])
    assert client.post(url(company, "import/"), one, format="json").status_code == 403
    assert upload(client, url(company, "csv/"), HEADER + "PAPER,1,\n").status_code == 403
    assert not Requisition.objects.exists()


def test_imported_draft_submits_normally(world):
    owner, requester, company, item, client = setup(world)
    client.force_login(requester)
    created = client.post(
        url(company, "import/"), body([{"item_code": "PAPER", "quantity": "4"}]), format="json"
    ).json()
    submitted = submit_requisition(requester, company.pk, created["id"], created["version"])
    assert submitted.status == "submitted" and submitted.number


@pytest.mark.django_db(transaction=True)
def test_postgres_import_runs_as_the_restricted_runtime_role(world, runtime_role):
    owner, requester, company, item, _ = setup(world)
    assert connection.vendor == "postgresql"
    lines = [{"item_code": "paper", "quantity": "3", "note": "Runtime"}]
    token = uuid.uuid4()
    with runtime_role():
        assert runtime_role_is_safe()
        with tenant_scope(requester, company.tenant_id):
            row, created = import_requisition(
                requester, company.pk, token, {"title": "Runtime"}, lines
            )
            assert created and row.status == "draft" and row.lines.count() == 1
            again, created = import_requisition(
                requester, company.pk, token, {"title": "Runtime"}, lines
            )
            assert not created and again.pk == row.pk
            with pytest.raises(RequisitionConflict):
                import_requisition(requester, company.pk, token, {"title": "Other"}, lines)
