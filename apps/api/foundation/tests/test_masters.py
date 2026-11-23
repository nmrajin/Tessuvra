import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import jsonschema
import pytest
from django.conf import settings
from django.contrib.admin.sites import site
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from django.test import override_settings

from foundation.access import change_member, save_role
from foundation.models import AuditEvent, Company, Membership, Tenant, TenantMembership, User
from foundation.tenancy import _database_scope, tenant_scope
from masters.models import Item, Partner, Unit
from masters.services import MasterConflict, save_master

pytestmark = pytest.mark.django_db


def url(company, kind, record=None):
    suffix = str(record.pk) + "/" if record else ""
    return f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/{kind}/{suffix}"


def catalog(actor, company, code="EA"):
    unit = save_master(Unit, actor, company.pk, {"code": code, "name": "Each"})
    item = save_master(
        Item, actor, company.pk, {"code": "PAPER", "name": "Paper", "base_unit_id": unit.pk}
    )
    partner = save_master(
        Partner,
        actor,
        company.pk,
        {"code": "PARTNER", "name": "Acme", "is_customer": True, "is_supplier": True},
    )
    return unit, item, partner


def test_master_create_read_update_and_contract_responses(world):
    actor, _, _, a, _, client = world
    unit = client.post(
        url(a, "units"), {"code": " ea ", "name": "Each", "decimal_places": 0}, format="json"
    )
    assert unit.status_code == 201
    assert unit.json()["code"] == "EA"
    item = client.post(
        url(a, "items"),
        {"code": "PAPER", "name": "Paper", "base_unit_id": unit.json()["id"], "kind": "stock"},
        format="json",
    )
    assert item.status_code == 201
    partner = client.post(
        url(a, "partners"),
        {"code": "ACME", "name": "Acme", "is_customer": True, "is_supplier": True},
        format="json",
    )
    assert partner.status_code == 201
    contract = json.loads(
        (Path(settings.BASE_DIR).parents[1] / "contracts/master-data.openapi.json").read_text()
    )
    for response, name in [(unit, "UnitRead"), (item, "ItemRead"), (partner, "PartnerRead")]:
        schema = {**contract["components"]["schemas"][name], "components": contract["components"]}
        jsonschema.validate(response.json(), schema)
    update = {
        "code": "EA",
        "name": "Each unit",
        "decimal_places": 0,
        "is_active": True,
        "version": 1,
    }
    path = url(a, "units") + unit.json()["id"] + "/"
    assert client.put(path, update, format="json").json()["version"] == 2
    assert client.put(path, update, format="json").status_code == 409
    assert (
        AuditEvent.objects.filter(company=a, actor=actor, action="master.unit.updated").count() == 1
    )
    assert client.delete(path).status_code == 405
    assert client.get(path).json()["name"] == "Each unit"


@pytest.mark.parametrize("kind", ["units", "items", "partners"])
def test_master_reads_and_writes_respect_company_grants(world, kind):
    actor, reader, other, a, b, client = world
    records = catalog(actor, a)
    foreign = catalog(other, b)
    index = {"units": 0, "items": 1, "partners": 2}[kind]
    assert client.get(url(b, kind)).status_code == 404
    assert client.get(url(a, kind, foreign[index])).status_code == 404
    client.force_login(reader)
    assert client.get(url(a, kind)).status_code == 403
    role = save_role(actor, a.pk, "Read masters", ["catalog.read", "partners.read"])
    member = Membership.objects.get(user=reader, company=a)
    change_member(actor, a.pk, member.pk, "member", role.pk, True)
    assert client.get(url(a, kind, records[index])).status_code == 200
    assert client.post(url(a, kind), {}, format="json").status_code == 403
    assert client.put(url(a, kind, records[index]), {}, format="json").status_code == 403
    assert (
        client.get(
            f"/admin/masters/{records[index]._meta.model_name}/?tenant={a.tenant_id}"
        ).status_code
        == 302
    )


def test_master_validation_and_fixed_identity_are_enforced_by_services(world):
    actor, _, other, a, b, client = world
    unit, item, partner = catalog(actor, a)
    foreign = save_master(Unit, other, b.pk, {"code": "EA", "name": "Foreign"})
    assert (
        client.post(
            url(a, "items"),
            {"code": "FORGED", "name": "Forged", "base_unit_id": str(foreign.pk)},
            format="json",
        ).status_code
        == 400
    )
    with pytest.raises(ValidationError):
        save_master(Unit, actor, a.pk, {"code": "ea", "name": "Duplicate"})
    for model, record, values in [
        (Unit, unit, {"decimal_places": 2}),
        (Item, item, {"base_unit_id": foreign.pk}),
        (Item, item, {"kind": "service"}),
        (Partner, partner, {"code": "DIFFERENT"}),
    ]:
        with pytest.raises(ValidationError):
            save_master(model, actor, a.pk, values, record_id=record.pk, expected_version=1)
    assert (
        client.post(
            url(a, "partners"),
            {"code": "NO-ROLE", "name": "Invalid", "is_customer": False, "is_supplier": False},
            format="json",
        ).status_code
        == 400
    )
    assert (
        client.post(
            url(a, "units"), {"code": "BAD", "name": "Invalid", "decimal_places": 7}, format="json"
        ).status_code
        == 400
    )
    assert (
        client.post(
            url(a, "units"),
            {"code": "BAD", "name": "Invalid", "tenant_id": str(uuid.uuid4())},
            format="json",
        ).status_code
        == 400
    )
    assert client.get(url(a, "units") + "?active=bogus").status_code == 400
    assert client.get(url(a, "units") + "?kind=stock").status_code == 400


def test_unit_archival_requires_archiving_active_items_first(world):
    actor, _, _, a, _, client = world
    unit, item, _ = catalog(actor, a)
    update = {
        "code": unit.code,
        "name": unit.name,
        "decimal_places": 0,
        "is_active": False,
        "version": 1,
    }
    rejected = client.put(url(a, "units", unit), update, format="json")
    assert rejected.status_code == 400
    assert isinstance(rejected.json()["fields"], dict)
    save_master(Item, actor, a.pk, {"is_active": False}, record_id=item.pk, expected_version=1)
    assert client.put(url(a, "units", unit), update, format="json").status_code == 200
    with pytest.raises(ValidationError):
        save_master(Item, actor, a.pk, {"is_active": True}, record_id=item.pk, expected_version=2)
    assert client.get(url(a, "items") + "?active=false").json()["count"] == 1
    assert client.get(url(a, "items", item)).status_code == 200


def test_search_filters_pagination_and_standalone_operations(world):
    actor, _, _, a, _, client = world
    _, _, partner = catalog(actor, a)
    for i in range(26):
        save_master(Partner, actor, a.pk, {"code": f"SUP-{i:02}", "name": f"Supplier {i}"})
    rows = client.get(url(a, "partners") + "?role=supplier").json()
    assert rows["count"] == 27 and len(rows["results"]) == 25 and rows["next"]
    assert len(client.get(url(a, "partners") + "?role=supplier&page=2").json()["results"]) == 2
    assert client.get(url(a, "partners") + "?role=both").json()["results"][0]["id"] == str(
        partner.pk
    )
    assert client.get(url(a, "partners") + "?search=SUP-25").json()["count"] == 1
    with override_settings(ERP_DEPLOYMENT_MODE="standalone", ERP_STANDALONE_TENANT_ID=a.tenant_id):
        assert (
            client.post(
                url(a, "units"), {"code": "HR", "name": "Hour", "decimal_places": 2}, format="json"
            ).status_code
            == 201
        )


def test_django_admin_uses_master_service_and_rejects_stale_edits(world):
    actor, _, other, a, b, client = world
    unit, _, _ = catalog(actor, a)
    foreign = save_master(Unit, other, b.pk, {"code": "PRIVATE", "name": "Private unit"})
    response = client.get(f"/admin/masters/item/add/?tenant={a.tenant_id}")
    assert response.status_code == 200
    assert foreign.pk not in set(
        response.context["adminform"].form.fields["base_unit"].queryset.values_list("pk", flat=True)
    )
    path = f"/admin/masters/unit/{unit.pk}/change/?tenant={a.tenant_id}"
    assert client.get(path).status_code == 200
    save_master(Unit, actor, a.pk, {"name": "Newer name"}, record_id=unit.pk, expected_version=1)
    response = client.post(
        path,
        {"name": "Stale admin name", "is_active": "on", "expected_version": 1, "_save": "Save"},
    )
    assert response.status_code == 302
    unit.refresh_from_db()
    assert unit.name == "Newer name" and unit.version == 2
    assert not site._registry[Unit].has_delete_permission(response.wsgi_request, unit)
    response = client.post(
        path, {"name": "Admin saved", "is_active": "on", "expected_version": 2, "_save": "Save"}
    )
    assert response.status_code == 302
    assert client.get(url(a, "units", unit)).json()["name"] == "Admin saved"


def test_master_contract_is_current_and_master_writes_require_csrf(world):
    actor, _, _, a, _, _ = world
    call_command("export_master_contract", check=True)
    from rest_framework.test import APIClient

    client = APIClient(enforce_csrf_checks=True)
    client.force_login(actor)
    assert client.post(url(a, "units"), {"code": "EA", "name": "Each"}).status_code == 403


@pytest.mark.django_db(transaction=True)
def test_postgres_master_policies_relationships_and_real_api_use_runtime_role(world, runtime_role):
    actor, _, other, a, b, client = world
    local = catalog(actor, a)
    same_tenant_other_unit = save_master(
        Unit, other, b.pk, {"code": "OTHER", "name": "Other company"}
    )
    foreign_actor = User.objects.create_user("foreign-master@example.test", "test-password-123!")
    tenant = Tenant.objects.create(name="Foreign master customer", slug="foreign-masters")
    TenantMembership.objects.create(tenant=tenant, user=foreign_actor)
    with tenant_scope(foreign_actor, tenant.pk):
        company = Company.objects.create(name="Foreign company", slug="foreign")
        Membership.objects.create(company=company, user=foreign_actor, role="admin")
        foreign = catalog(foreign_actor, company)
    with runtime_role():
        with _database_scope(None):
            for model in [Unit, Item, Partner]:
                assert model.all_objects.count() == 0
        with tenant_scope(actor, a.tenant_id):
            assert set(Item.all_objects.values_list("pk", flat=True)) == {local[1].pk}
            for model in [Unit, Item, Partner]:
                assert not model.all_objects.filter(tenant=tenant).exists()
            with pytest.raises(IntegrityError), transaction.atomic():
                Item.objects.filter(pk=local[1].pk).update(base_unit_id=same_tenant_other_unit.pk)
            with pytest.raises(IntegrityError), transaction.atomic():
                Unit.objects.filter(pk=local[0].pk).update(updated_by_id=foreign_actor.pk)
            with (
                pytest.raises(DatabaseError) as denied,
                transaction.atomic(),
                connection.cursor() as cursor,
            ):
                cursor.execute(
                    "UPDATE masters_unit SET tenant_id=%s WHERE id=%s", [tenant.pk, local[0].pk]
                )
            assert denied.value.__cause__.sqlstate == "42501"
        assert client.get(url(a, "items", local[1])).status_code == 200
        assert client.get(url(company, "items", foreign[1])).status_code == 404
        assert client.get(f"/admin/masters/unit/?tenant={a.tenant_id}").status_code == 200


@pytest.mark.django_db(transaction=True)
def test_postgres_master_edits_and_unit_archival_serialize(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row-lock correctness runs in CI.")
    actor, _, _, a, _, _ = world
    unit = save_master(Unit, actor, a.pk, {"code": "EA", "name": "Each"})

    def run(barrier, operation):
        connections.close_all()
        try:
            barrier.wait(timeout=10)
            with tenant_scope(actor, a.tenant_id):
                operation()
            return True
        except (ValidationError, MasterConflict):
            return False
        finally:
            connections.close_all()

    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                run,
                barrier,
                lambda: save_master(
                    Unit, actor, a.pk, {"name": "Edit"}, record_id=unit.pk, expected_version=1
                ),
            )
            for _ in range(2)
        ]
        assert sorted(f.result(timeout=15) for f in futures) == [False, True]
    unit.refresh_from_db()
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        operations = [
            lambda: save_master(
                Item, actor, a.pk, {"code": "RACE", "name": "Race item", "base_unit_id": unit.pk}
            ),
            lambda: save_master(
                Unit, actor, a.pk, {"is_active": False}, record_id=unit.pk, expected_version=2
            ),
        ]
        futures = [pool.submit(run, barrier, operation) for operation in operations]
        assert sorted(f.result(timeout=15) for f in futures) == [False, True]


def test_master_export_requires_separate_grant_and_applies_scope_filters_and_csv_escaping(world):
    import csv
    from io import StringIO

    from foundation.models import AuditEvent, CompanyRole, Membership

    owner, member, foreign_owner, company, foreign, client = world
    save_master(
        Partner,
        owner,
        company.pk,
        {
            "code": "BUYER",
            "name": "=1+1",
            "is_customer": True,
            "is_supplier": False,
            "address": 'Line 1, "suite"\nLine 2',
            "phone": "+880123",
        },
    )
    save_master(Partner, owner, company.pk, {"code": "VENDOR", "name": "Vendor"})
    save_master(
        Partner,
        foreign_owner,
        foreign.pk,
        {
            "code": "PRIVATE",
            "name": "Private customer",
            "is_customer": True,
        },
    )
    endpoint = (
        f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/master-data/export/partners/"
    )
    role = CompanyRole.objects.create(
        company=company, name="Partner reader", permissions=["partners.read"]
    )
    Membership.objects.filter(company=company, user=member).update(custom_role=role)
    client.force_login(member)
    denied = client.get(endpoint, HTTP_ACCEPT="text/csv")
    assert denied.status_code == 403
    assert denied["Content-Type"] == "application/json"
    client.force_login(owner)
    response = client.get(endpoint, {"role": "customer", "active": "true"}, HTTP_ACCEPT="text/csv")
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    assert response["Content-Disposition"] == 'attachment; filename="tessuvra-partners.csv"'
    rows = list(csv.DictReader(StringIO(response.content.decode("utf-8-sig"))))
    assert [row["code"] for row in rows] == ["BUYER"]
    assert rows[0]["name"] == "'=1+1" and rows[0]["phone"] == "'+880123"
    assert rows[0]["address"] == 'Line 1, "suite"\nLine 2'
    assert AuditEvent.objects.get(company=company, action="masters.exported").metadata == {
        "kind": "partners",
        "rows": 1,
    }


def test_master_export_limit_leaves_no_partial_download_or_audit(world, monkeypatch):
    from foundation.models import AuditEvent

    owner, _, _, company, _, client = world
    for index in range(2):
        save_master(Unit, owner, company.pk, {"code": f"EA{index}", "name": "Each"})
    monkeypatch.setattr("masters.exports.MAX_ROWS", 1)
    endpoint = (
        f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/master-data/export/units/"
    )
    result = client.get(endpoint)
    assert result.status_code == 409 and result.data["code"] == "master_export_limit"
    assert not result.has_header("Content-Disposition")
    assert not AuditEvent.objects.filter(company=company, action="masters.exported").exists()
