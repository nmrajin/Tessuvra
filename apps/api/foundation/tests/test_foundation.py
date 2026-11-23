import uuid

import pytest
from django.contrib.admin.sites import site
from django.core.exceptions import ValidationError
from django.test import Client, RequestFactory
from rest_framework.test import APIClient

from foundation.configuration import default_configuration
from foundation.models import (
    AuditEvent,
    Company,
    ConfigurationRevision,
    Membership,
    User,
    WorkReference,
)
from foundation.services import Conflict, create_draft, publish_revision
from foundation.tenancy import tenant_scope

pytestmark = pytest.mark.django_db


def path(company, suffix):
    return f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/{suffix}"


def test_anonymous_cannot_read_company(world):
    _, _, _, a, _, _ = world
    response = APIClient().get(path(a, "bootstrap/"))
    assert response.status_code == 403
    assert response.data["code"] == "authentication_required"


def test_company_context_never_defaults_and_unknown_or_foreign_ids_are_hidden(world):
    *_, a, b, client = world
    assert client.get(path(a, "bootstrap/")).data["company"]["name"] == "Alpha"
    assert client.get(path(b, "bootstrap/")).status_code == 404
    assert client.get(f"/api/v1/companies/{uuid.uuid4()}/bootstrap/").status_code == 404
    assert client.get("/api/v1/companies/bootstrap/").status_code == 404


def test_reader_cannot_draft_publish_or_create_but_can_read(world):
    _, reader, _, a, _, client = world
    client.force_login(reader)
    assert client.get(path(a, "bootstrap/")).status_code == 200
    assert client.get(path(a, "configuration/")).status_code == 403
    assert client.post(path(a, "configuration/"), {}, format="json").status_code == 403
    revision = ConfigurationRevision.objects.filter(company=a).first()
    assert client.post(path(a, f"configuration/{revision.pk}/publish/")).status_code == 403
    assert client.post(path(a, "work-references/"), {"code": "X", "title": "X"}).status_code == 403
    assert client.get(path(a, "activity/")).status_code == 403


def test_configuration_stays_draft_until_publish_and_does_not_change_other_company(world):
    _, _, _, a, b, client = world
    payload = default_configuration()
    payload["brand"]["display_name"] = "Changed company"
    draft = client.post(
        path(a, "configuration/"), {"payload": payload, "base_version": 1}, format="json"
    )
    assert draft.status_code == 201
    assert (
        client.get(path(a, "bootstrap/")).data["configuration"]["payload"]["brand"]["display_name"]
        == "Alpha"
    )
    published = client.post(path(a, f"configuration/{draft.data['id']}/publish/"))
    assert published.status_code == 200
    assert client.get(path(a, "bootstrap/")).data["configuration"]["payload"] == payload
    assert (
        ConfigurationRevision.objects.get(company=b, version=1).payload["brand"]["display_name"]
        == "Beta"
    )
    assert (
        ConfigurationRevision.objects.get(company=a, version=1).payload["brand"]["display_name"]
        == "Alpha"
    )
    assert AuditEvent.objects.filter(company=a, action="configuration.published").count() == 2


def test_stale_drafts_and_republishing_are_rejected(world):
    admin, _, _, a, _, _ = world
    one = create_draft(admin, a.pk, default_configuration(), 1)
    two = create_draft(admin, a.pk, default_configuration(), 1)
    publish_revision(admin, a.pk, two.pk)
    with pytest.raises(Conflict):
        publish_revision(admin, a.pk, one.pk)
    with pytest.raises(Conflict):
        publish_revision(admin, a.pk, two.pk)
    with pytest.raises(Conflict):
        create_draft(admin, a.pk, default_configuration(), 1)


@pytest.mark.parametrize("change", ["unknown", "script", "planned_module", "duplicate_module"])
def test_unsupported_configuration_rejected(world, change):
    _, _, _, a, _, client = world
    payload = default_configuration()
    if change == "unknown":
        payload["execute"] = "untrusted"
    elif change == "script":
        payload["brand"]["accent"] = "url(javascript:untrusted)"
    elif change == "planned_module":
        payload["modules"] = ["manufacturing"]
    else:
        payload["modules"] = ["projects", "projects"]
    response = client.post(
        path(a, "configuration/"), {"payload": payload, "base_version": 1}, format="json"
    )
    assert response.status_code == 400


def test_foreign_revision_and_body_company_injection_rejected(world):
    _, _, _, a, b, client = world
    foreign = ConfigurationRevision.objects.filter(company=b).first()
    assert client.post(path(a, f"configuration/{foreign.pk}/publish/")).status_code == 404
    response = client.post(
        path(a, "work-references/"),
        {"code": "X", "title": "X", "company": str(b.pk)},
        format="json",
    )
    assert response.status_code == 400
    assert not WorkReference.objects.exists()


def test_work_search_and_pagination_are_company_scoped_and_duplicate_code_rejected(world):
    admin, _, other, a, b, client = world
    WorkReference.objects.bulk_create(
        [
            WorkReference(company=a, code=f"A-{i}", title=f"Alpha {i}", created_by=admin)
            for i in range(28)
        ]
    )
    WorkReference.objects.create(company=b, code="SECRET", title="Beta private", created_by=other)
    first = client.get(path(a, "work-references/"))
    assert first.data["count"] == 28
    assert len(first.data["results"]) == 25
    assert len(client.get(path(a, "work-references/?page=2")).data["results"]) == 3
    assert client.get(path(a, "work-references/?search=private")).data["count"] == 0
    assert (
        client.post(path(a, "work-references/"), {"code": "A-0", "title": "Duplicate"}).status_code
        == 400
    )
    assert (
        client.post(path(b, "work-references/"), {"code": "B", "title": "Foreign"}).status_code
        == 404
    )


def test_disabled_module_prevents_new_records_preserves_history(world):
    admin, _, _, a, _, client = world
    assert (
        client.post(path(a, "work-references/"), {"code": "A", "title": "Allowed"}).status_code
        == 201
    )
    payload = default_configuration()
    payload["modules"] = []
    revision = create_draft(admin, a.pk, payload, 1)
    publish_revision(admin, a.pk, revision.pk)
    assert (
        client.post(path(a, "work-references/"), {"code": "B", "title": "Blocked"}).status_code
        == 403
    )
    assert client.get(path(a, "work-references/")).data["count"] == 1


def test_revoked_membership_and_inactive_company_lose_access(world):
    admin, _, _, a, _, client = world
    Membership.objects.filter(user=admin, company=a).update(is_active=False)
    assert client.get(path(a, "bootstrap/")).status_code == 404
    Membership.objects.filter(user=admin, company=a).update(is_active=True)
    a.is_active = False
    a.save()
    assert client.get(path(a, "bootstrap/")).status_code == 404


def test_csrf_required_for_login_and_authenticated_writes_and_logout(world):
    _, _, _, a, _, _ = world
    client = Client(enforce_csrf_checks=True)
    credentials = {"email": "OWNER@example.test", "password": "test-password-123!"}
    assert client.post("/api/v1/auth/login/", credentials).status_code == 403
    session = client.get("/api/v1/session/")
    assert not session.json()["authenticated"]
    token = client.cookies["csrftoken"].value
    assert (
        client.post("/api/v1/auth/login/", credentials, HTTP_X_CSRFTOKEN=token).status_code == 200
    )
    assert client.cookies["sessionid"]["httponly"]
    assert (
        client.post(path(a, "work-references/"), {"code": "A", "title": "Unsafe"}).status_code
        == 403
    )
    assert client.post("/api/v1/auth/logout/").status_code == 403
    token = client.cookies["csrftoken"].value
    assert client.post("/api/v1/auth/logout/", HTTP_X_CSRFTOKEN=token).status_code == 204
    assert not client.get("/api/v1/session/").json()["authenticated"]


def test_admin_lists_and_related_company_choices_are_scoped_and_immutable(world):
    admin, _, _, a, b, _ = world
    request = RequestFactory().get("/admin/")
    request.user = admin
    model_admin = site._registry[ConfigurationRevision]
    assert set(model_admin.get_queryset(request).values_list("company_id", flat=True)) == {a.pk}
    company_field = ConfigurationRevision._meta.get_field("company")
    assert set(
        model_admin.formfield_for_foreignkey(company_field, request).queryset.values_list(
            "pk", flat=True
        )
    ) == {a.pk}
    revision = ConfigurationRevision.objects.filter(company=a).first()
    assert not model_admin.has_change_permission(request, revision)
    assert not model_admin.has_delete_permission(request, revision)
    assert not site._registry[User].has_view_permission(request)
    assert site._registry[Membership].has_change_permission(request)
    # Company administrators can now manage access through the shared service.
    assert not site._registry[Membership].has_add_permission(request)
    browser = Client()
    browser.force_login(admin)
    foreign = ConfigurationRevision.objects.filter(company=b).first()
    response = browser.get(
        f"/admin/foundation/configurationrevision/{foreign.pk}/change/?tenant={a.tenant_id}"
    )
    assert response.status_code in {302, 403, 404}
    assert b"Beta" not in response.content


def test_admin_cannot_forge_a_foreign_company_draft(world):
    admin, _, _, a, b, _ = world
    client = Client()
    client.force_login(admin)
    before = ConfigurationRevision.objects.filter(company=b).count()
    response = client.post(
        f"/admin/foundation/configurationrevision/add/?tenant={a.tenant_id}",
        {
            "company": str(b.pk),
            "base_version": 1,
            "payload": __import__("json").dumps(default_configuration()),
            "_save": "Save",
        },
    )
    assert response.status_code == 200
    assert ConfigurationRevision.objects.filter(company=b).count() == before


def test_admin_can_add_valid_draft_through_same_service(world):
    admin, _, _, a, _, _ = world
    client = Client()
    client.force_login(admin)
    response = client.post(
        f"/admin/foundation/configurationrevision/add/?tenant={a.tenant_id}",
        {
            "company": str(a.pk),
            "base_version": 1,
            "payload": __import__("json").dumps(default_configuration()),
            "_save": "Save",
        },
    )
    assert response.status_code == 302
    assert AuditEvent.objects.filter(company=a, action="configuration.drafted").count() == 2


def test_email_identity_unique_ignoring_case(world):
    with pytest.raises(ValidationError):
        User(email="OWNER@example.test").full_clean(exclude=["password"])


def test_non_object_json_inputs_return_validation_errors(world):
    _, _, _, a, _, client = world
    for body in [[{}], "invalid", 123, None]:
        response = client.generic(
            "POST",
            path(a, "configuration/"),
            __import__("json").dumps(body),
            content_type="application/json",
        )
        assert response.status_code == 400
        assert response.data["code"] == "invalid"


def test_admin_stale_base_is_a_form_error_and_saves_nothing(world):
    admin, _, _, a, _, _ = world
    client = Client()
    client.force_login(admin)
    before = ConfigurationRevision.objects.filter(company=a).count()
    response = client.post(
        f"/admin/foundation/configurationrevision/add/?tenant={a.tenant_id}",
        {
            "company": str(a.pk),
            "base_version": 0,
            "payload": __import__("json").dumps(default_configuration()),
            "_save": "Save",
        },
    )
    assert response.status_code == 200
    assert "base_version" in response.context["adminform"].form.errors
    assert ConfigurationRevision.objects.filter(company=a).count() == before


def test_admin_recovers_when_configuration_changes_after_form_validation(world, monkeypatch):
    admin, _, _, a, _, _ = world
    client = Client()
    client.force_login(admin)
    before = ConfigurationRevision.objects.filter(company=a).count()

    def competing_publication(*args, **kwargs):
        raise Conflict()

    monkeypatch.setattr("foundation.admin.create_draft", competing_publication)
    response = client.post(
        f"/admin/foundation/configurationrevision/add/?tenant={a.tenant_id}",
        {
            "company": str(a.pk),
            "base_version": 1,
            "payload": __import__("json").dumps(default_configuration()),
            "_save": "Save",
        },
        follow=True,
    )
    assert response.status_code == 200
    assert any("Configuration changed" in str(message) for message in response.context["messages"])
    assert ConfigurationRevision.objects.filter(company=a).count() == before


def test_new_company_has_no_enabled_work_module_before_first_publication(world):
    admin, _, _, _, _, client = world
    company = Company.objects.create(name="Unconfigured", slug="unconfigured")
    Membership.objects.create(user=admin, company=company, role="admin")
    data = client.get(path(company, "bootstrap/")).data
    assert data["configuration"]["version"] == 0
    assert data["configuration"]["payload"]["modules"] == []
    assert (
        client.post(path(company, "work-references/"), {"code": "A", "title": "A"}).status_code
        == 403
    )


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_drafts_allocate_distinct_versions(world):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connection, connections

    if connection.vendor != "postgresql":
        pytest.skip("Row-lock behavior must be tested on PostgreSQL (CI).")
    admin, _, _, company, _, _ = world

    def run(_):
        try:
            with tenant_scope(admin, company.tenant_id):
                return create_draft(admin, company.pk, default_configuration(), 1).version
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        versions = list(pool.map(run, range(2)))
    assert sorted(versions) == [2, 3]


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_publications_have_one_winner(world):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connection, connections

    if connection.vendor != "postgresql":
        pytest.skip("Row-lock behavior must be tested on PostgreSQL (CI).")
    admin, _, _, company, _, _ = world
    drafts = [create_draft(admin, company.pk, default_configuration(), 1) for _ in range(2)]

    def run(revision):
        try:
            with tenant_scope(admin, company.tenant_id):
                publish_revision(admin, company.pk, revision.pk)
            return "published"
        except Conflict:
            return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(run, drafts))
    assert sorted(outcomes) == ["conflict", "published"]


def test_independent_configuration_review_requires_distinct_active_reviewer(world, settings):
    from foundation.models import CompanyRole

    author, reviewer, outsider, company, _, client = world
    settings.ERP_REQUIRE_CONFIG_REVIEW = True
    role = CompanyRole.objects.create(
        company=company,
        name="Reviewer",
        permissions=["configuration.read", "configuration.publish"],
    )
    Membership.objects.filter(company=company, user=reviewer).update(custom_role=role)
    changed = default_configuration()
    changed["brand"]["display_name"] = "Independently reviewed"
    draft = create_draft(author, company.pk, changed, 1)
    other = create_draft(author, company.pk, default_configuration(), 1)
    endpoint = path(company, f"configuration/{draft.pk}/publish/")
    denied = client.post(endpoint)
    assert denied.status_code == 403
    assert denied.data["code"] == "independent_configuration_review_required"
    assert client.get(path(company, "bootstrap/")).data["configuration"][
        "requires_independent_review"
    ]

    client.force_login(outsider)
    assert client.post(endpoint).status_code == 404
    client.force_login(reviewer)
    revisions = client.get(path(company, "configuration/")).json()["revisions"]
    selected = next(row for row in revisions if row["id"] == str(draft.pk))
    assert selected["created_by"] == author.email and not selected["prepared_by_me"]
    assert client.post(endpoint).status_code == 200
    assert client.post(path(company, f"configuration/{other.pk}/publish/")).status_code == 409
    draft.refresh_from_db()
    assert draft.created_by_id == author.pk and draft.published_by_id == reviewer.pk
    assert client.get(path(company, "bootstrap/")).json()["configuration"]["payload"] == changed


def test_django_admin_cannot_publish_own_initial_configuration(world, settings):
    author, _, _, _, _, _ = world
    settings.ERP_REQUIRE_CONFIG_REVIEW = True
    company = Company.objects.create(name="New business", slug="new-business")
    Membership.objects.create(company=company, user=author, role="admin")
    draft = create_draft(author, company.pk, default_configuration(), 0)
    client = Client()
    client.force_login(author)
    response = client.post(
        f"/admin/foundation/configurationrevision/?tenant={company.tenant_id}",
        {"action": "publish_selected", "_selected_action": [str(draft.pk)], "index": "0"},
        follow=True,
    )
    assert response.status_code == 200
    assert any(
        "different authorized reviewer" in str(message) for message in response.context["messages"]
    )
    draft.refresh_from_db()
    assert draft.status == ConfigurationRevision.Status.DRAFT


def test_bootstrap_standalone_is_pinned_and_does_not_restore_disabled_membership(world, settings):
    from django.core.management import call_command
    from django.core.management.base import CommandError

    from foundation.models import Tenant, TenantMembership

    operator, _, _, _, _, _ = world
    operator.is_superuser = True
    operator.save(update_fields=["is_superuser"])
    values = {
        "name": "Dedicated business",
        "slug": "dedicated-business",
        "operator_email": operator.email,
    }
    with pytest.raises(CommandError, match="explicit standalone"):
        call_command("bootstrap_standalone", **values)
    settings.ERP_DEPLOYMENT_MODE = "standalone"
    settings.ERP_STANDALONE_TENANT_ID = uuid.uuid4()
    call_command("bootstrap_standalone", **values)
    call_command("bootstrap_standalone", **values)
    tenant = Tenant.objects.get(pk=settings.ERP_STANDALONE_TENANT_ID)
    member = TenantMembership.objects.get(tenant=tenant, user=operator)
    assert member.role == "admin"
    member.is_active = False
    member.save(update_fields=["is_active"])
    with pytest.raises(CommandError, match="different access"):
        call_command("bootstrap_standalone", **values)
    member.refresh_from_db()
    assert not member.is_active
