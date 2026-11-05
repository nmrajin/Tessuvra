from django.core.management.base import BaseCommand, CommandError

from foundation.models import Company, Membership, TenantMembership, User
from foundation.services import audit
from foundation.tenancy import tenant_scope


class Command(BaseCommand):
    help = "Operator-only initial company and administrator provisioning; no email is sent."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--operator-email", required=True)
        parser.add_argument("--admin-email", required=True)
        parser.add_argument("--name", required=True)
        parser.add_argument("--slug", required=True)

    def handle(self, *args, **options):
        operator = User.objects.filter(
            email__iexact=options["operator_email"], is_active=True, is_superuser=True
        ).first()
        admin = User.objects.filter(email__iexact=options["admin_email"], is_active=True).first()
        if not operator or not admin:
            raise CommandError(
                "An active platform operator and existing administrator are required."
            )
        with tenant_scope(operator, options["tenant"]) as tenant:
            member, _ = TenantMembership.objects.get_or_create(
                tenant=tenant,
                user=admin,
            )
            if not member.is_active:
                raise CommandError("Explicitly restore customer membership before provisioning.")
            company = Company(
                name=options["name"], slug=options["slug"], tenant_id=member.tenant_id
            )
            company.full_clean()
            company.save()
            Membership.objects.create(company=company, user=admin, role="admin")
            audit(company, operator, "company.provisioned", company)
            self.stdout.write(self.style.SUCCESS(str(company.pk)))
