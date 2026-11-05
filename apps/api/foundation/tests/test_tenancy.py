import uuid
from contextlib import contextmanager

import pytest
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import override_settings
from rest_framework.exceptions import NotFound

from foundation.configuration import default_configuration
from foundation.models import (
    AuditEvent,
    Company,
    ConfigurationRevision,
    Membership,
    Tenant,
    TenantMembership,
    User,
    WorkReference,
)
from foundation.services import create_draft, create_work_reference, publish_revision
from foundation.tenancy import (
    _database_scope,
    current_tenant_id,
    runtime_role_is_safe,
    tenant_scope,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def another(world):
    actor = User.objects.create_user("customer-b@example.test", "test-password-123!", is_staff=True)
    tenant = Tenant.objects.create(name="Another customer", slug="another")
    TenantMembership.objects.create(user=actor, tenant=tenant, role="admin")
    with tenant_scope(actor, tenant.pk):
        company = Company.objects.create(name="Private customer B", slug="alpha")
        Membership.objects.create(company=company, user=actor, role="admin")
        draft = create_draft(actor, company.pk, default_configuration(), 0)
        publish_revision(actor, company.pk, draft.pk)
        create_work_reference(actor, company.pk, code="SECRET-B", title="Private customer B work")
    return actor, tenant, company


def url(tenant, company, suffix="bootstrap/"):
    return f"/api/v1/tenants/{tenant}/companies/{company}/{suffix}"


def test_session_only_lists_currently_authorized_customer_accounts(world, another):
    actor, _, _, a, b, client = world
    _, foreign, company = another
    session = client.get("/api/v1/session/").json()
    assert {t["id"] for t in session["tenants"]} == {str(a.tenant_id)}
    assert {c["id"] for c in session["tenants"][0]["companies"]} == {str(a.pk)}
    TenantMembership.objects.create(user=actor, tenant=foreign, role="member")
    # Tenant membership alone grants no company access or company-admin rights.
    session = client.get("/api/v1/session/").json()
    assert next(t for t in session["tenants"] if t["id"] == str(foreign.pk))["companies"] == []
    assert client.get(url(foreign.pk, company.pk)).status_code == 404
    assert client.get(url(a.tenant_id, b.pk)).status_code == 404


def test_customer_and_company_context_cannot_be_forged_even_for_dual_members(world, another):
    actor, _, _, a, _, client = world
    _, tenant, company = another
    assert client.get(url(tenant.pk, company.pk)).status_code == 404
    TenantMembership.objects.create(user=actor, tenant=tenant, role="admin")
    with tenant_scope(actor, tenant.pk):
        Membership.objects.create(user=actor, company=company, role="admin")
    assert client.get(url(tenant.pk, company.pk)).status_code == 200
    assert client.get(url(tenant.pk, a.pk)).status_code == 404
    assert client.get(url(a.tenant_id, company.pk)).status_code == 404
    assert client.get(f"/api/v1/companies/{a.pk}/bootstrap/").status_code == 404
    assert (
        client.post(
            url(a.tenant_id, a.pk, "work-references/"),
            {"code": "INJECT", "title": "Injection", "tenant_id": str(tenant.pk)},
            format="json",
        ).status_code
        == 400
    )


@pytest.mark.parametrize("revocation", ["membership", "tenant"])
def test_revoked_or_inactive_tenant_overrides_existing_company_access(world, revocation):
    actor, _, _, a, _, client = world
    if revocation == "membership":
        TenantMembership.objects.filter(user=actor, tenant_id=a.tenant_id).update(is_active=False)
    else:
        Tenant.objects.filter(pk=a.tenant_id).update(is_active=False)
    assert client.get(url(a.tenant_id, a.pk)).status_code == 404
    assert client.get("/api/v1/session/").json()["tenants"] == []
    assert client.get(f"/admin/?tenant={a.tenant_id}").status_code == 404


def test_unscoped_orm_fails_closed_and_scopes_restore_after_errors(world, another):
    actor, _, _, a, _, _ = world
    other, tenant, company = another
    assert current_tenant_id() == a.tenant_id
    with _database_scope(None):
        assert not Company.objects.exists()
        assert not ConfigurationRevision.objects.exists()
        with pytest.raises(ValidationError):
            Company.objects.create(name="No customer", slug="no-customer")
    with pytest.raises(ValueError), tenant_scope(other, tenant.pk):
        assert set(Company.objects.values_list("pk", flat=True)) == {company.pk}
        raise ValueError("task failure")
    assert current_tenant_id() == a.tenant_id
    with pytest.raises(ValidationError):
        Company.objects.filter(pk=a.pk).update(tenant_id=tenant.pk)
    assert (
        create_work_reference(actor, a.pk, code="AFTER", title="Original scope").tenant_id
        == a.tenant_id
    )


def test_customer_scoped_jobs_require_an_authorized_actor(world, another):
    actor, _, _, a, _, _ = world
    other, tenant, company = another
    with _database_scope(None), pytest.raises(NotFound):
        create_work_reference(actor, a.pk, code="NONE", title="Unscoped")
    with tenant_scope(other, tenant.pk):
        work = create_work_reference(other, company.pk, code="TASK", title="Scoped task")
        assert work.tenant_id == tenant.pk
        assert AuditEvent.objects.filter(object_id=str(work.pk)).get().tenant_id == tenant.pk


def test_admin_scopes_related_choices_and_rejects_conflicting_form_context(world, another):
    actor, _, _, a, _, client = world
    _, tenant, company = another
    TenantMembership.objects.create(user=actor, tenant=tenant, role="admin")
    with tenant_scope(actor, tenant.pk):
        Membership.objects.create(company=company, user=actor, role="admin")
    path = f"/admin/foundation/configurationrevision/add/?tenant={a.tenant_id}"
    form = client.get(path)
    assert form.status_code == 200
    assert company.pk not in set(
        form.context["adminform"].form.fields["company"].queryset.values_list("pk", flat=True)
    )
    before = ConfigurationRevision.objects.count()
    response = client.post(
        path,
        {
            "_tenant": str(tenant.pk),
            "company": str(a.pk),
            "base_version": 1,
            "payload": __import__("json").dumps(default_configuration()),
        },
    )
    assert response.status_code == 409
    assert ConfigurationRevision.objects.count() == before
    assert client.get("/admin/foundation/configurationrevision/").status_code in {302, 403}


def test_standalone_locks_customer_without_hosted_billing_dependency(world, another):
    actor, _, _, a, _, client = world
    _, tenant, company = another
    TenantMembership.objects.create(user=actor, tenant=tenant, role="admin")
    with override_settings(ERP_DEPLOYMENT_MODE="standalone", ERP_STANDALONE_TENANT_ID=a.tenant_id):
        session = client.get("/api/v1/session/").json()
        assert session["deployment_mode"] == "standalone"
        assert [t["id"] for t in session["tenants"]] == [str(a.tenant_id)]
        assert client.get(url(tenant.pk, company.pk)).status_code == 404
        assert (
            client.post(
                url(a.tenant_id, a.pk, "work-references/"),
                {"code": "LOCAL", "title": "Local operation"},
                format="json",
            ).status_code
            == 201
        )


def test_production_rejects_unprotected_or_privileged_database_role(world):
    actor, _, _, a, _, _ = world
    with override_settings(ERP_ENFORCE_RUNTIME_ROLE=True), pytest.raises(ImproperlyConfigured):
        with tenant_scope(actor, a.tenant_id):
            pytest.fail("Privileged/development role must not serve production tenant data")


@pytest.fixture
def runtime_role():
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL runtime-role/RLS verification runs in CI.")
    role = "erp_test_" + uuid.uuid4().hex[:16]
    quoted = connection.ops.quote_name(role)
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE ROLE {quoted} NOSUPERUSER NOBYPASSRLS NOINHERIT")
        cursor.execute(f"GRANT USAGE ON SCHEMA public TO {quoted}")
        cursor.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {quoted}"
        )
        cursor.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {quoted}")

    @contextmanager
    def use_role():
        with transaction.atomic(), override_settings(ERP_ENFORCE_RUNTIME_ROLE=True):
            with connection.cursor() as cursor:
                cursor.execute(f"SET LOCAL ROLE {quoted}")
            assert runtime_role_is_safe()
            yield

    try:
        yield use_role
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP OWNED BY {quoted}")
            cursor.execute(f"DROP ROLE {quoted}")


@pytest.mark.django_db(transaction=True)
def test_postgres_rls_denies_unscoped_reads_even_with_unfiltered_manager(
    world, another, runtime_role
):
    actor, _, _, a, b, _ = world
    other, tenant, company = another
    create_work_reference(actor, a.pk, code="VISIBLE-A", title="Customer A test record")
    owned_models = [Company, Membership, ConfigurationRevision, WorkReference, AuditEvent]
    with runtime_role():
        for model in owned_models:
            assert model.all_objects.count() == 0
        with tenant_scope(actor, a.tenant_id):
            assert set(Company.all_objects.values_list("pk", flat=True)) == {a.pk, b.pk}
            for model in owned_models:
                assert set(model.all_objects.values_list("tenant_id", flat=True)) == {a.tenant_id}
            with tenant_scope(other, tenant.pk):
                assert set(Company.all_objects.values_list("pk", flat=True)) == {company.pk}
                for model in owned_models:
                    assert set(model.all_objects.values_list("tenant_id", flat=True)) == {tenant.pk}
            with pytest.raises(ValueError), tenant_scope(other, tenant.pk):
                raise ValueError("Roll back the nested customer's operation")
            assert set(Company.all_objects.values_list("pk", flat=True)) == {a.pk, b.pk}
        assert Company.all_objects.count() == 0  # Same reused connection, no stale tenant.


@pytest.mark.django_db(transaction=True)
def test_postgres_rejects_forged_tenant_writes_and_cross_tenant_relationships(
    world, another, runtime_role
):
    actor, _, _, a, _, _ = world
    _, tenant, foreign_company = another
    with runtime_role(), tenant_scope(actor, a.tenant_id):
        with (
            pytest.raises(DatabaseError) as denied,
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(
                "INSERT INTO foundation_company "
                "(id,tenant_id,name,slug,currency,timezone,is_active) "
                "VALUES (%s,%s,'forged','forged','BDT','UTC',true)",
                [uuid.uuid4(), tenant.pk],
            )
        assert denied.value.__cause__.sqlstate == "42501"
        with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO foundation_workreference "
                "(id,tenant_id,company_id,code,title,description,created_by_id,created_at) "
                "VALUES (%s,%s,%s,'BAD','Bad link','',%s,NOW())",
                [uuid.uuid4(), a.tenant_id, foreign_company.pk, actor.pk],
            )


@pytest.mark.django_db(transaction=True)
def test_postgres_real_api_and_admin_run_under_non_owner_runtime_role(world, another, runtime_role):
    _, _, _, a, _, client = world
    _, foreign, company = another
    with runtime_role():
        assert client.get(url(a.tenant_id, a.pk)).status_code == 200
        assert client.get(url(foreign.pk, company.pk)).status_code == 404
        response = client.get(f"/admin/foundation/configurationrevision/?tenant={a.tenant_id}")
        assert response.status_code == 200
        assert b"Private customer B" not in response.content
        assert Company.all_objects.count() == 0
