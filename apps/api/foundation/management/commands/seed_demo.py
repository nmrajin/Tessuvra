import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from foundation.configuration import default_configuration
from foundation.models import Company, Membership, Tenant, TenantMembership, User, WorkReference
from foundation.services import (
    create_draft,
    create_work_reference,
    current_revision,
    publish_revision,
)
from foundation.tenancy import tenant_scope


class Command(BaseCommand):
    help = "Opt-in local demo companies. Never runs automatically or in production."

    @transaction.atomic
    def handle(self, *args, **options):
        password = os.getenv("DEMO_PASSWORD")
        if not settings.DEBUG or not password or len(password) < 12:
            raise CommandError("Set DEBUG and a DEMO_PASSWORD of at least 12 characters.")
        owner, created = User.objects.get_or_create(
            email="owner@example.test",
            defaults={"first_name": "Demo", "is_staff": True},
        )
        if created:
            owner.set_password(password)
            owner.save()
        for customer_slug, customer_name, companies in [
            (
                "omilique-demo",
                "Omilique Demo Account",
                [
                    ("omilique-demo", "Omilique Demo", "Work package", "#176b5b"),
                    ("services-demo", "Northstar Services Demo", "Engagement", "#6146a6"),
                ],
            ),
            (
                "horizon-demo",
                "Horizon Demo Account",
                [
                    ("omilique-demo", "Horizon Operations Demo", "Project", "#3860a5"),
                ],
            ),
        ]:
            tenant, _ = Tenant.objects.get_or_create(
                slug=customer_slug, defaults={"name": customer_name}
            )
            TenantMembership.objects.get_or_create(
                tenant=tenant, user=owner, defaults={"role": "admin"}
            )
            with tenant_scope(owner, tenant.pk):
                for slug, name, label, accent in companies:
                    company, _ = Company.objects.get_or_create(slug=slug, defaults={"name": name})
                    Membership.objects.get_or_create(
                        user=owner,
                        company=company,
                        defaults={"role": Membership.Role.ADMIN},
                    )
                    if current_revision(company) is None:
                        payload = default_configuration()
                        payload["brand"] = {"display_name": name, "accent": accent}
                        payload["labels"]["work_reference"] = label
                        revision = create_draft(owner, company.pk, payload, 0)
                        publish_revision(owner, company.pk, revision.pk)
                    if not WorkReference.objects.filter(company=company).exists():
                        create_work_reference(
                            owner,
                            company.pk,
                            code="WP-001",
                            title="Foundation pilot",
                            description="Explicit demo record. No production data is loaded.",
                        )
        self.stdout.write(
            "Demo ready: owner@example.test (password supplied through DEMO_PASSWORD)."
        )
