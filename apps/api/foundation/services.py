from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied

from .access import require_permission
from .configuration import validate_configuration
from .models import AuditEvent, Company, ConfigurationRevision, Membership, WorkReference
from .tenancy import authorized_tenant, current_tenant_id


class IndependentReviewRequired(PermissionDenied):
    default_code = "independent_configuration_review_required"
    default_detail = "A different authorized reviewer must publish this configuration draft."


class Conflict(APIException):
    status_code = 409
    default_detail = "Configuration changed. Reload the published version before saving."
    default_code = "configuration_conflict"


def membership_for(user, company_id, *, admin=False):
    authorized_tenant(user, current_tenant_id())
    membership = (
        Membership.objects.select_related("company")
        .filter(
            user=user,
            company_id=company_id,
            is_active=True,
            company__is_active=True,
        )
        .first()
    )
    if membership is None:
        raise NotFound("Company not found.")
    if admin and membership.role != Membership.Role.ADMIN:
        raise PermissionDenied("A company administrator is required.")
    return membership


def current_revision(company):
    return (
        ConfigurationRevision.objects.filter(
            company=company,
            status=ConfigurationRevision.Status.PUBLISHED,
        )
        .order_by("-version")
        .first()
    )


def audit(company, actor, action, obj, **metadata):
    AuditEvent.objects.create(
        company=company,
        actor=actor,
        action=action,
        object_id=str(obj.pk),
        metadata=metadata,
    )


@transaction.atomic
def create_draft(actor, company_id, payload, base_version):
    # Lock the parent even when it has no revisions yet. Prevent duplicate version allocation.
    require_permission(actor, company_id, "configuration.draft")
    company = get_object_or_404(Company.objects.select_for_update(), pk=company_id, is_active=True)
    require_permission(actor, company.pk, "configuration.draft")
    validate_configuration(payload)
    published = current_revision(company)
    if base_version != (published.version if published else 0):
        raise Conflict()
    latest = ConfigurationRevision.objects.filter(company=company).aggregate(v=Max("version"))["v"]
    revision = ConfigurationRevision.objects.create(
        company=company,
        version=(latest or 0) + 1,
        base_version=base_version,
        payload=payload,
        created_by=actor,
    )
    audit(company, actor, "configuration.drafted", revision, version=revision.version)
    return revision


@transaction.atomic
def publish_revision(actor, company_id, revision_id):
    require_permission(actor, company_id, "configuration.publish")
    company = get_object_or_404(Company.objects.select_for_update(), pk=company_id, is_active=True)
    require_permission(actor, company.pk, "configuration.publish")
    revision = ConfigurationRevision.objects.filter(company=company, pk=revision_id).first()
    if revision is None:
        raise NotFound("Revision not found.")
    if revision.status != ConfigurationRevision.Status.DRAFT:
        raise Conflict("This revision has already been published.")
    if settings.ERP_REQUIRE_CONFIG_REVIEW and revision.created_by_id == actor.pk:
        raise IndependentReviewRequired()
    published = current_revision(company)
    if revision.base_version != (published.version if published else 0):
        raise Conflict("Another revision was published. Create a new draft from it.")
    validate_configuration(revision.payload)
    revision.status = ConfigurationRevision.Status.PUBLISHED
    revision.published_by = actor
    revision.published_at = timezone.now()
    revision.save(update_fields=["status", "published_by", "published_at"])
    audit(company, actor, "configuration.published", revision, version=revision.version)
    return revision


@transaction.atomic
def create_work_reference(actor, company_id, **values):
    membership = require_permission(actor, company_id, "work.create")
    # Serialize writes with configuration publication, including module disablement.
    get_object_or_404(Company.objects.select_for_update(), pk=company_id, is_active=True)
    membership = require_permission(actor, company_id, "work.create")
    config = current_revision(membership.company)
    if config is None or "projects" not in config.payload["modules"]:
        raise PermissionDenied("Work references are not enabled for this company.")
    work = WorkReference(
        tenant_id=membership.tenant_id, company=membership.company, created_by=actor, **values
    )
    work.full_clean()
    work.save()
    audit(membership.company, actor, "work_reference.created", work, code=work.code)
    return work
