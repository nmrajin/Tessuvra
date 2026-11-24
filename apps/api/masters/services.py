"""Audited master-data commands shared by HTTP and Django admin."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import APIException

from foundation.access import require_permission
from foundation.models import Company
from foundation.services import audit
from foundation.tenancy import current_tenant_id

from .models import Item, Partner, Unit


class MasterConflict(APIException):
    status_code = 409
    default_code = "master_conflict"
    default_detail = "This record changed. Reload it before saving your changes."


COMMANDS = {
    Unit: ("catalog.manage", {"code", "name", "decimal_places", "is_active"}),
    Item: ("catalog.manage", {"code", "name", "kind", "base_unit_id", "description", "is_active"}),
    Partner: (
        "partners.manage",
        {"code", "name", "is_customer", "is_supplier", "email", "phone", "address", "is_active"},
    ),
}


@transaction.atomic
def save_master(model, actor, company_id, values, *, record_id=None, expected_version=None):
    permission, allowed = COMMANDS[model]
    require_permission(actor, company_id, permission)
    company = get_object_or_404(Company.objects.select_for_update(), pk=company_id, is_active=True)
    require_permission(actor, company_id, permission)
    if set(values) - allowed:
        raise ValidationError("Unsupported master-data field.")
    values = dict(values)
    for field in ["code", "name", "email", "phone", "address", "description"]:
        if field in values:
            values[field] = values[field].strip()
    if "code" in values:
        values["code"] = values["code"].upper()
    record = (
        get_object_or_404(model.objects, company=company, pk=record_id)
        if record_id
        else model(
            company=company, tenant_id=current_tenant_id(), created_by=actor, updated_by=actor
        )
    )
    if record_id:
        if expected_version != record.version:
            raise MasterConflict()
        immutable = ["code"]
        if model is Unit:
            immutable += ["decimal_places"]
        elif model is Item:
            immutable += ["kind", "base_unit_id"]
        for field in immutable:
            if field in values and str(values[field]) != str(getattr(record, field)):
                raise ValidationError({field: "This field is fixed after creation."})
        record.version += 1
    for field, value in values.items():
        setattr(record, field, value)
    if model is Item:
        unit = Unit.objects.filter(company=company, pk=record.base_unit_id).first()
        if unit is None:
            raise ValidationError({"base_unit_id": "Select a unit in this company."})
        if not unit.is_active and (not record_id or record.is_active):
            raise ValidationError({"base_unit_id": "Select an active unit in this company."})
    if model is Unit and not record.is_active:
        if Item.objects.filter(base_unit_id=record.pk, is_active=True).exists():
            raise ValidationError("Archive active items using this unit before archiving the unit.")
    record.updated_by = actor
    record.full_clean()
    record.save()
    audit(
        company,
        actor,
        f"master.{model._meta.model_name}.{'updated' if record_id else 'created'}",
        record,
        code=record.code,
        version=record.version,
        is_active=record.is_active,
    )
    return record


def require_master_import(actor, company_id, model):
    manage, _ = COMMANDS[model]
    group = manage.split(".")[0]
    require_permission(actor, company_id, f"{group}.read")
    require_permission(actor, company_id, manage)
    require_permission(actor, company_id, f"{group}.import")


@transaction.atomic
def save_master_batch(model, actor, company_id, rows, *, preview):
    require_master_import(actor, company_id, model)
    company = get_object_or_404(Company.objects.select_for_update(), pk=company_id, is_active=True)
    require_master_import(actor, company_id, model)
    issues = []
    # Run the normal create command so previews and imports enforce the same rules.
    # Each row has a savepoint. The batch rolls back as a unit on preview or row errors.
    for line, values in rows:
        try:
            if model.objects.filter(company=company, code__iexact=values["code"]).exists():
                raise ValidationError({"code": "This code already exists in the company or file."})
            if model is Item:
                unit_id = (
                    Unit.objects.filter(company=company, code__iexact=values["base_unit_code"])
                    .values_list("pk", flat=True)
                    .first()
                )
                if unit_id is None:
                    raise ValidationError({"base_unit_code": "Choose a unit in this company."})
                values = {**values, "base_unit_id": unit_id}
                values.pop("base_unit_code")
            save_master(model, actor, company_id, values)
        except ValidationError as error:
            messages = (
                error.message_dict
                if hasattr(error, "message_dict")
                else {"__all__": error.messages}
            )
            for field, errors in messages.items():
                if field == "base_unit_id":
                    field = "base_unit_code"
                for message in errors:
                    issues.append(
                        {
                            "line": line,
                            "message": f"{field}: {message}" if field != "__all__" else message,
                        }
                    )
    if preview or issues:
        transaction.set_rollback(True)
    else:
        audit(
            company,
            actor,
            "masters.imported",
            company,
            kind=f"{model._meta.model_name}s",
            rows=len(rows),
        )
    return issues
