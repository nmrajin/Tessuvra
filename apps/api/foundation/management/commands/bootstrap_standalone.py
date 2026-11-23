from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from foundation.models import Tenant, TenantMembership, User
from foundation.tenancy import runtime_role_is_safe


class Command(BaseCommand):
    help = "Initialize the configured dedicated customer for an existing platform operator."

    def add_arguments(self, parser):
        parser.add_argument("--name", required=True)
        parser.add_argument("--slug", required=True)
        parser.add_argument("--operator-email", required=True)

    @transaction.atomic
    def handle(self, *args, **options):
        if settings.ERP_DEPLOYMENT_MODE != "standalone" or not settings.ERP_STANDALONE_TENANT_ID:
            raise CommandError("This command requires an explicit standalone customer ID.")
        if settings.ERP_ENFORCE_RUNTIME_ROLE and not runtime_role_is_safe():
            raise CommandError("Use the restricted runtime connection after applying migrations.")
        operator = User.objects.filter(
            email__iexact=options["operator_email"], is_active=True, is_superuser=True
        ).first()
        if not operator:
            raise CommandError(
                "Create an active platform operator before bootstrapping the customer."
            )
        tenant = Tenant(
            pk=settings.ERP_STANDALONE_TENANT_ID, name=options["name"].strip(), slug=options["slug"]
        )
        try:
            tenant.full_clean(validate_unique=False)
            existing, created = Tenant.objects.get_or_create(
                pk=tenant.pk, defaults={"name": tenant.name, "slug": tenant.slug}
            )
        except (ValidationError, IntegrityError) as error:
            raise CommandError(
                "Use a valid, available dedicated customer name and slug."
            ) from error
        if not created:
            member = TenantMembership.objects.filter(
                tenant=existing, user=operator, is_active=True, role=TenantMembership.Role.ADMIN
            ).exists()
            if (
                not existing.is_active
                or not member
                or (existing.name, existing.slug) != (tenant.name, tenant.slug)
            ):
                raise CommandError(
                    "The dedicated customer already exists with different access or details."
                )
            self.stdout.write(f"Dedicated customer already initialized: {existing.pk}")
            return
        TenantMembership.objects.create(
            tenant=existing, user=operator, role=TenantMembership.Role.ADMIN
        )
        self.stdout.write(f"Dedicated customer initialized: {existing.pk}")
