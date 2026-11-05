import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from rest_framework.exceptions import PermissionDenied

from foundation.access import change_member, save_role
from foundation.configuration import default_configuration
from foundation.models import AuditEvent, Company, Membership, Tenant, TenantMembership, User
from foundation.services import create_draft, publish_revision
from foundation.tenancy import _database_scope, tenant_scope
from masters.models import Item, Unit
from masters.services import save_master
from purchasing.models import (
    ApprovalDecision,
    ApprovalPolicy,
    NumberSequence,
    Requisition,
    RequisitionLine,
)
from purchasing.services import (
    RequisitionConflict,
    cancel_requisition,
    decide_requisition,
    save_policy,
    save_requisition,
    submit_requisition,
)

pytestmark = pytest.mark.django_db


def setup(world, required=1):
    owner, requester, other, company, _, client = world
    config = default_configuration()
    config["modules"].append("purchasing")
    publish_revision(owner, company.pk, create_draft(owner, company.pk, config, 1).pk)
    role = save_role(
        owner, company.pk, "Requester", ["purchasing.read", "purchasing.create", "catalog.read"]
    )
    member = Membership.objects.get(company=company, user=requester)
    change_member(owner, company.pk, member.pk, "member", role.pk, True)
    unit = save_master(Unit, owner, company.pk, {"code": "EA", "name": "Each"})
    item = save_master(
        Item, owner, company.pk, {"code": "PAPER", "name": "Paper", "base_unit_id": unit.pk}
    )
    save_policy(owner, company.pk, [owner.pk], required, 0)
    return owner, requester, company, item, client


def values(item, quantity="2"):
    return {"title": "Office supplies", "lines": [{"item_id": str(item.pk), "quantity": quantity}]}


def draft(requester, company, item):
    return save_requisition(requester, company.pk, values(item), client_token=uuid.uuid4())[0]


def url(company, suffix=""):
    return f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/requisitions/{suffix}"


@pytest.mark.parametrize("mode", ["saas", "standalone"])
def test_requisition_api_lifecycle_idempotency_and_immutable_snapshots(world, mode, settings):
    owner, requester, company, item, client = setup(world)
    settings.ERP_DEPLOYMENT_MODE = mode
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    client.force_login(requester)
    body = {**values(item), "client_token": str(uuid.uuid4())}
    response = client.post(url(company), body, format="json")
    assert response.status_code == 201, response.data
    data = response.json()
    assert data["status"] == "draft" and data["number"] is None and data["can_submit"]
    assert client.post(url(company), body, format="json").json()["id"] == data["id"]
    assert (
        client.post(url(company), {**body, "title": "Different"}, format="json").status_code == 409
    )
    path = url(company, data["id"] + "/")
    response = client.post(path + "submit/", {"version": 1}, format="json")
    assert response.status_code == 200, response.data
    submitted = response.json()
    assert submitted["number"].endswith("-000001") and submitted["status"] == "submitted"
    assert client.post(path + "submit/", {"version": 1}, format="json").status_code == 409
    assert client.put(path, {**values(item), "version": 2}, format="json").status_code == 409
    save_master(
        Item,
        owner,
        company.pk,
        {"name": "Renamed paper", "is_active": False},
        record_id=item.pk,
        expected_version=1,
    )
    assert client.get(path).json()["lines"][0]["item_name"] == "Paper"
    client.force_login(owner)
    approved = client.post(
        path + "decide/", {"version": 2, "approved": True, "note": "Needed"}, format="json"
    )
    assert approved.status_code == 200, approved.data
    assert approved.json()["status"] == "approved" and len(approved.json()["decisions"]) == 1
    assert (
        client.post(path + "decide/", {"version": 3, "approved": True}, format="json").status_code
        == 409
    )
    assert (
        client.post(path + "cancel/", {"version": 3, "note": "Cancel"}, format="json").status_code
        == 409
    )
    assert client.delete(path).status_code == 405
    listing = client.get(url(company)).json()
    assert listing["count"] == 1
    assert listing["results"][0]["number"] == submitted["number"]
    assert "lines" not in listing["results"][0]
    assert "policy_snapshot" not in listing["results"][0]
    assert NumberSequence.objects.get(company=company).value == 1
    assert Requisition.objects.filter(company=company).count() == 1
    assert (
        AuditEvent.objects.filter(company=company, action="purchasing.requisition_approved").count()
        == 1
    )


def test_self_approval_is_blocked_even_for_administrators(world):
    owner, _, company, item, _ = setup(world)
    approver = User.objects.create_user("approver@example.test", "password-123!")
    TenantMembership.objects.create(tenant_id=company.tenant_id, user=approver)
    Membership.objects.create(company=company, user=approver, role="admin")
    save_policy(owner, company.pk, [owner.pk, approver.pk], 1, 1)
    row = draft(owner, company, item)
    submit_requisition(owner, company.pk, row.pk, 1)
    with pytest.raises(PermissionDenied):
        decide_requisition(owner, company.pk, row.pk, 2, True)
    assert decide_requisition(approver, company.pk, row.pk, 2, True).status == "approved"


def test_policy_snapshot_quorum_and_duplicate_votes(world):
    owner, requester, company, item, _ = setup(world)
    second = User.objects.create_user("second@example.test", "password-123!")
    TenantMembership.objects.create(tenant_id=company.tenant_id, user=second)
    Membership.objects.create(company=company, user=second, role="admin")
    save_policy(owner, company.pk, [owner.pk, second.pk], 2, 1)
    row = draft(requester, company, item)
    submit_requisition(requester, company.pk, row.pk, 1)
    save_policy(owner, company.pk, [owner.pk], 1, 2)
    assert decide_requisition(owner, company.pk, row.pk, 2, True).status == "submitted"
    with pytest.raises(RequisitionConflict):
        decide_requisition(owner, company.pk, row.pk, 3, True)
    assert decide_requisition(second, company.pk, row.pk, 3, True).status == "approved"
    row.refresh_from_db()
    assert row.policy_snapshot["required_approvals"] == 2


def test_disabled_module_keeps_history_decisions_and_cancellation(world):
    owner, requester, company, item, client = setup(world)
    pending = draft(requester, company, item)
    submit_requisition(requester, company.pk, pending.pk, 1)
    cancel = draft(requester, company, item)
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, default_configuration(), 2).pk
    )
    with pytest.raises(PermissionDenied):
        draft(requester, company, item)
    client.force_login(requester)
    assert client.get(url(company)).json()["count"] == 2
    assert not client.get(url(company, str(cancel.pk) + "/")).json()["can_edit"]
    assert (
        cancel_requisition(requester, company.pk, cancel.pk, 1, "No longer needed").status
        == "cancelled"
    )
    assert (
        decide_requisition(owner, company.pk, pending.pk, 2, False, "Insufficient detail").status
        == "rejected"
    )


@pytest.mark.parametrize(
    "quantity", ["0", "-1", "1.5", "NaN", "Infinity", "1000000000000", "0.0000001"]
)
def test_quantity_validation_and_foreign_active_masters(world, quantity):
    _, requester, company, item, _ = setup(world)
    with pytest.raises(ValidationError):
        save_requisition(requester, company.pk, values(item, quantity), client_token=uuid.uuid4())
    assert not Requisition.objects.exists()


def test_stale_edit_archived_items_permissions_and_policy_validation(world):
    owner, requester, company, item, client = setup(world)
    row = draft(requester, company, item)
    save_requisition(requester, company.pk, values(item), record_id=row.pk, expected_version=1)
    with pytest.raises(RequisitionConflict):
        save_requisition(requester, company.pk, values(item), record_id=row.pk, expected_version=1)
    save_master(
        Item, owner, company.pk, {"is_active": False}, record_id=item.pk, expected_version=1
    )
    with pytest.raises(ValidationError):
        submit_requisition(requester, company.pk, row.pk, 2)
    assert not NumberSequence.objects.exists()
    with pytest.raises(ValidationError):
        save_policy(owner, company.pk, [requester.pk], 1, 1)
    with pytest.raises(RequisitionConflict):
        save_policy(owner, company.pk, [owner.pk], 1, 0)
    client.force_login(requester)
    policy_url = url(company).replace("requisitions/", "requisition-policy/")
    assert client.put(policy_url, {}, format="json").status_code == 403
    other = world[4]
    assert client.get(url(other)).status_code == 404
    assert (
        client.post(
            url(company),
            {**values(item), "client_token": str(uuid.uuid4()), "status": "approved"},
            format="json",
        ).status_code
        == 400
    )


@pytest.mark.django_db(transaction=True)
def test_concurrent_submissions_allocate_distinct_numbers_and_reject_replays(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks required.")
    owner, requester, company, item, _ = setup(world)
    first, second = draft(requester, company, item), draft(requester, company, item)
    barrier = Barrier(2)

    def submit(record_id):
        connections.close_all()
        try:
            actor = User.objects.get(pk=requester.pk)
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                return submit_requisition(actor, company.pk, record_id, 1).number
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        numbers = list(pool.map(submit, [first.pk, second.pk]))
    assert len(set(numbers)) == 2
    assert {number.rsplit("-", 1)[1] for number in numbers} == {"000001", "000002"}
    with pytest.raises(RequisitionConflict):
        submit_requisition(requester, company.pk, first.pk, 1)
    assert NumberSequence.objects.get(company=company).value == 2


@pytest.mark.django_db(transaction=True)
def test_purchasing_rls_scope_relationships_and_connection_reuse(world, runtime_role):
    owner, requester, company, item, _ = setup(world)
    row = draft(requester, company, item)
    submit_requisition(requester, company.pk, row.pk, 1)
    decide_requisition(owner, company.pk, row.pk, 2, True)
    row.refresh_from_db()
    tenant = Tenant.objects.create(name="Another customer", slug="another-customer")
    TenantMembership.objects.create(tenant=tenant, user=owner)
    with tenant_scope(owner, tenant.pk):
        foreign = Company.objects.create(name="Foreign", slug="foreign")
    with runtime_role():
        with tenant_scope(owner, company.tenant_id):
            for model in [
                Requisition,
                RequisitionLine,
                ApprovalDecision,
                ApprovalPolicy,
                NumberSequence,
            ]:
                assert model.all_objects.count() == 1
            with pytest.raises(IntegrityError), transaction.atomic():
                RequisitionLine.objects.filter(requisition=row).update(company=world[4])
            with pytest.raises(IntegrityError), transaction.atomic():
                Requisition.objects.filter(pk=row.pk).update(company=world[4])
        with _database_scope(None):
            for model in [
                Requisition,
                RequisitionLine,
                ApprovalDecision,
                ApprovalPolicy,
                NumberSequence,
            ]:
                assert model.all_objects.count() == 0
        with tenant_scope(owner, tenant.pk):
            assert Requisition.all_objects.count() == 0
            with pytest.raises(IntegrityError), transaction.atomic():
                Requisition.objects.create(
                    company=foreign,
                    created_by=owner,
                    updated_by=owner,
                    title="Forged",
                    client_token=uuid.uuid4(),
                    creation_hash="x" * 64,
                    supplier_id=None,
                    work_reference_id=None,
                    policy_id=row.policy_id,
                )


def test_policy_native_admin_uses_versioned_service_and_scope(world):
    owner, _, company, _, client = setup(world)
    policy = ApprovalPolicy.objects.get(company=company)
    path = f"/admin/purchasing/approvalpolicy/{policy.pk}/change/?tenant={company.tenant_id}"
    response = client.get(path)
    assert response.status_code == 200
    assert set(dict(response.context["adminform"].form.fields["approvers"].choices)) == {
        str(owner.pk)
    }
    response = client.post(
        path,
        {
            "approvers": [str(owner.pk)],
            "required_approvals": 1,
            "expected_version": 1,
            "_save": "Save",
        },
    )
    assert response.status_code == 302
    policy.refresh_from_db()
    assert policy.version == 2
    response = client.post(
        path,
        {
            "approvers": [str(owner.pk)],
            "required_approvals": 1,
            "expected_version": 1,
            "_save": "Save",
        },
    )
    assert response.status_code == 302
    policy.refresh_from_db()
    assert policy.version == 2


@pytest.mark.django_db(transaction=True)
def test_parallel_create_retries_and_approval_retries_have_one_effect(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks required.")
    owner, requester, company, item, _ = setup(world)
    token, barrier = uuid.uuid4(), Barrier(2)

    def create(_):
        connections.close_all()
        try:
            actor = User.objects.get(pk=requester.pk)
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                row, created = save_requisition(actor, company.pk, values(item), client_token=token)
                return row.pk, created
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, [0, 1]))
    assert results[0][0] == results[1][0] and sum(result[1] for result in results) == 1
    row = Requisition.objects.get(pk=results[0][0])
    submit_requisition(requester, company.pk, row.pk, 1)
    barrier = Barrier(2)

    def approve(_):
        connections.close_all()
        try:
            actor = User.objects.get(pk=owner.pk)
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                try:
                    return decide_requisition(actor, company.pk, row.pk, 2, True).status
                except RequisitionConflict:
                    return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(approve, [0, 1])) == ["approved", "conflict"]
    assert ApprovalDecision.objects.filter(requisition=row).count() == 1


def test_approval_policy_rejects_roles_without_document_read(world):
    owner, requester, company, _, _ = setup(world)
    role = save_role(owner, company.pk, "No document access", ["purchasing.approve"])
    member = Membership.objects.get(company=company, user=requester)
    change_member(owner, company.pk, member.pk, "member", role.pk, True)
    with pytest.raises(ValidationError):
        save_policy(owner, company.pk, [requester.pk], 1, 1)
