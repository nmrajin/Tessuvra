import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from foundation.configuration import default_configuration


@pytest.mark.django_db(transaction=True)
def test_existing_companies_backfill_separate_customers_and_preserve_former_actors():
    executor = MigrationExecutor(connection)
    initial = [("foundation", "0001_initial")]
    latest = [("foundation", "0003_require_tenant")]
    executor.migrate(initial)
    try:
        old = executor.loader.project_state(initial).apps
        User = old.get_model("foundation", "User")
        Company = old.get_model("foundation", "Company")
        Membership = old.get_model("foundation", "Membership")
        Revision = old.get_model("foundation", "ConfigurationRevision")
        owner = User.objects.create(email="migration-owner@example.test")
        former = User.objects.create(email="former@example.test")
        a = Company.objects.create(name="Legacy A", slug="legacy-a")
        b = Company.objects.create(name="Legacy B", slug="legacy-b")
        Membership.objects.create(user_id=owner.pk, company_id=a.pk, role="admin", is_active=True)
        Revision.objects.create(
            company_id=a.pk,
            version=1,
            base_version=0,
            payload=default_configuration(),
            created_by_id=former.pk,
        )
        executor = MigrationExecutor(connection)
        executor.migrate(latest)
        current = executor.loader.project_state(latest).apps
        Company = current.get_model("foundation", "Company")
        TenantMembership = current.get_model("foundation", "TenantMembership")
        Revision = current.get_model("foundation", "ConfigurationRevision")
        migrated_a = Company.objects.get(pk=a.pk)
        migrated_b = Company.objects.get(pk=b.pk)
        assert migrated_a.tenant_id != migrated_b.tenant_id
        assert TenantMembership.objects.get(
            tenant_id=migrated_a.tenant_id, user_id=owner.pk
        ).is_active
        assert not TenantMembership.objects.get(
            tenant_id=migrated_a.tenant_id, user_id=former.pk
        ).is_active
        assert Revision.objects.get(company_id=a.pk).tenant_id == migrated_a.tenant_id
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
