import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import jsonschema
import pytest
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import override_settings
from rest_framework.test import APIClient

from foundation.access import change_member, save_role
from foundation.models import AuditEvent, Membership
from masters.models import Item, Partner, Unit
from masters.services import save_master

pytestmark = pytest.mark.django_db


def url(company, collection):
    scope = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    return f"{scope}master-data/import/{collection}/"


def submit(client, company, collection, content, mode="preview"):
    return client.post(
        url(company, collection),
        {"mode": mode, "file": SimpleUploadedFile("input.csv", content, content_type="text/csv")},
        format="multipart",
    )


@pytest.mark.parametrize(
    ("collection", "model", "csv", "code", "expected"),
    [
        ("units", Unit, "name,code,decimal_places\r\nMètre, m ,2\r\n", "M", {"decimal_places": 2}),
        (
            "items",
            Item,
            'code,name,base_unit_code,kind,description\nsvc,Consulting,hr,service,"Multi\nline"\n',
            "SVC",
            {"kind": "service", "description": "Multi\nline"},
        ),
        (
            "partners",
            Partner,
            'code,name,is_customer,is_supplier\nacme,"Acme, Ltd.",TRUE,FALSE\n',
            "ACME",
            {"is_customer": True, "is_supplier": False},
        ),
    ],
)
def test_preview_and_import_use_normal_master_rules(world, collection, model, csv, code, expected):
    actor, _, _, company, _, client = world
    unit = save_master(Unit, actor, company.pk, {"code": "HR", "name": "Hour"})
    csv = csv.encode("utf-8-sig")
    template = client.get(url(company, collection))
    assert template["Content-Type"] == "text/csv; charset=utf-8"
    assert (
        template["Content-Disposition"]
        == f'attachment; filename="tessuvra-{collection}-template.csv"'
    )
    assert template.content.startswith(b"code,name,is_active,")
    assert (b"base_unit_code" in template.content) == (collection == "items")
    preview = submit(client, company, collection, csv)
    assert preview.status_code == 200
    assert preview.json() == {"rows": 1, "created": 0, "issues": []}
    schema = json.loads(
        (Path(settings.BASE_DIR).parents[1] / "contracts/master-data.openapi.json").read_text()
    )["components"]
    jsonschema.validate(preview.json(), {**schema["schemas"]["ImportResult"], "components": schema})
    assert not model.objects.filter(company=company, code=code).exists()
    assert not AuditEvent.objects.filter(company=company, metadata__code=code).exists()
    response = submit(client, company, collection, csv, "import")
    assert response.status_code == 200
    assert response.json() == {"rows": 1, "created": 1, "issues": []}
    record = model.objects.get(company=company, code=code)
    assert (record.version, record.created_by, record.updated_by, record.is_active) == (
        1,
        actor,
        actor,
        True,
    )
    for field, value in expected.items():
        assert getattr(record, field) == value
    if model is Item:
        assert record.base_unit_id == unit.pk
    assert AuditEvent.objects.filter(company=company, metadata__code=code).count() == 1
    assert AuditEvent.objects.get(company=company, action="masters.imported").metadata == {
        "kind": collection,
        "rows": 1,
    }
    retry = submit(client, company, collection, csv, "import").json()
    assert retry["created"] == 0
    assert "already exists" in retry["issues"][0]["message"]
    assert model.objects.filter(company=company, code=code).count() == 1
    assert AuditEvent.objects.filter(company=company, action="masters.imported").count() == 1


def test_invalid_batch_reports_physical_lines_and_rolls_back_records_and_audit(world):
    actor, _, other, company, foreign, client = world
    save_master(Unit, actor, company.pk, {"code": "EA", "name": "Each"})
    save_master(Unit, actor, company.pk, {"code": "OLD", "name": "Archived", "is_active": False})
    save_master(Unit, other, foreign.pk, {"code": "FOREIGN", "name": "Foreign"})
    original_audits = AuditEvent.objects.filter(company=company).count()
    csv = (
        b"code,name,base_unit_code,description\n"
        b'good,Good,EA,"First\nsecond"\n'
        b"\n"
        b"GOOD,Duplicate,EA,\n"
        b"missing,Missing,FOREIGN,\n"
        b"archived,Archived unit,OLD,\n"
        b"invalid,,EA,\n"
        b"shape,Wrong,EA\n"
    )
    preview = submit(client, company, "items", csv).json()
    assert preview["rows"] == 6
    assert preview["created"] == 0
    assert [issue["line"] for issue in preview["issues"]] == [5, 6, 7, 8, 9]
    assert "already exists" in preview["issues"][0]["message"]
    assert "unit in this company" in preview["issues"][1]["message"]
    assert "active unit" in preview["issues"][2]["message"]
    assert submit(client, company, "items", csv, "import").json() == preview
    assert not Item.objects.filter(company=company).exists()
    assert AuditEvent.objects.filter(company=company).count() == original_audits


@pytest.mark.parametrize(
    ("csv", "message"),
    [
        (b"code,code,name\nea,x,Each\n", "template headers"),
        (b"code,name,company_id\nea,Each,123\n", "template headers"),
        (b"code,name\n", "Add at least one record"),
        (b"code,name\nea,\xff", "UTF-8"),
        (b"code,name\nea,\x00", "invalid text"),
        (b'code,name\nea,"unclosed\n', "format around line 2"),
        (b"code,name\n" + b"x,y\n" * 201, "batches of 200"),
        (b"x" * (512 * 1024 + 1), "up to 512 KiB"),
    ],
)
def test_upload_rejects_bad_headers_encoding_and_size(world, csv, message):
    _, _, _, company, _, client = world
    response = submit(client, company, "units", csv, "import")
    assert response.status_code == 400
    assert message in response.json()["fields"]["file"][0]
    assert not Unit.objects.filter(company=company).exists()


def test_import_requires_company_authorization_an_explicit_grant_and_production_mfa(world):
    actor, member, _, company, foreign, client = world
    file = b"code,name\nEA,Each\n"
    assert submit(client, foreign, "units", file).status_code == 404
    role = save_role(actor, company.pk, "Catalog editor", ["catalog.read", "catalog.manage"])
    membership = Membership.objects.get(company=company, user=member)
    change_member(actor, company.pk, membership.pk, "member", role.pk, True)
    client.force_login(member)
    assert client.get(url(company, "units")).status_code == 403
    assert submit(client, company, "units", file).status_code == 403
    allowed = save_role(
        actor, company.pk, "Catalog importer", ["catalog.read", "catalog.manage", "catalog.import"]
    )
    change_member(actor, company.pk, membership.pk, "member", allowed.pk, True)
    assert submit(client, company, "partners", file).status_code == 403
    with override_settings(ERP_REQUIRE_ADMIN_MFA=True):
        blocked = submit(client, company, "units", file, "import")
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "mfa_enrollment_required"
    assert submit(client, company, "units", file, "import").json()["created"] == 1


@pytest.mark.django_db(transaction=True)
def test_import_runs_using_the_restricted_postgresql_role(world, runtime_role):
    _, _, _, company, _, client = world
    with runtime_role():
        result = submit(client, company, "units", b"code,name\nEA,Each\n", "import")
        assert result.status_code == 200
        assert result.json()["created"] == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_imports_commit_a_complete_batch_only_once(world):
    if connection.vendor != "postgresql":
        pytest.skip("Company locking requires PostgreSQL.")
    actor, _, _, company, _, _ = world
    start = Barrier(2)

    def attempt(code):
        try:
            client = APIClient()
            client.force_login(actor)
            start.wait(timeout=10)
            return submit(
                client, company, "units", f"code,name\n{code},New\nEA,Each\n".encode(), "import"
            ).json()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["A", "B"]))
    assert sorted(result["created"] for result in results) == [0, 2]
    winner = "A" if results[0]["created"] else "B"
    assert set(Unit.objects.filter(company=company).values_list("code", flat=True)) == {
        "EA",
        winner,
    }
    assert AuditEvent.objects.filter(company=company, action="masters.imported").count() == 1
