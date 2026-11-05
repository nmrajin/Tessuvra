import pytest
from rest_framework.test import APIClient

from foundation.configuration import default_configuration
from foundation.models import Company, Membership, Tenant, TenantMembership, User
from foundation.services import create_draft, publish_revision
from foundation.tenancy import _tenant_id, tenant_scope


@pytest.fixture
def world():
    admin = User.objects.create_user("owner@example.test", "test-password-123!", is_staff=True)
    reader = User.objects.create_user("member@example.test", "test-password-123!")
    other = User.objects.create_user("other@example.test", "test-password-123!", is_staff=True)
    tenant = Tenant.objects.create(name="Test customer", slug="test-customer")
    for user in [admin, reader, other]:
        TenantMembership.objects.create(
            tenant=tenant, user=user, role="admin" if user != reader else "member"
        )
    with tenant_scope(admin, tenant.pk):
        a = Company.objects.create(name="Alpha", slug="alpha")
        b = Company.objects.create(name="Beta", slug="beta")
        Membership.objects.create(user=admin, company=a, role="admin")
        Membership.objects.create(user=reader, company=a, role="member")
        Membership.objects.create(user=other, company=b, role="admin")
        for company, actor in [(a, admin), (b, other)]:
            config = default_configuration()
            config["brand"]["display_name"] = company.name
            revision = create_draft(actor, company.pk, config, 0)
            publish_revision(actor, company.pk, revision.pk)
    client = APIClient()
    client.force_login(admin)
    # Default Python scope for fixture inspection; real requests establish their own
    # transaction scope. No transaction is held open across concurrency tests.
    token = _tenant_id.set(tenant.pk)
    try:
        yield admin, reader, other, a, b, client
    finally:
        _tenant_id.reset(token)
