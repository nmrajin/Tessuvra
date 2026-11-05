"""Versioned, company-serialized requisition commands shared by API and admin."""

import hashlib
import json
from decimal import Decimal, InvalidOperation
from uuid import UUID
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied

from foundation.access import permissions_for, require_permission
from foundation.models import Company, Membership, WorkReference
from foundation.services import audit, current_revision
from foundation.tenancy import current_tenant_id
from masters.models import Item, Partner

from .models import ApprovalDecision, ApprovalPolicy, NumberSequence, Requisition, RequisitionLine


class RequisitionConflict(APIException):
    status_code = 409
    default_code = "requisition_conflict"
    default_detail = "This document changed. Reload it before continuing."


def eligible_approvers(company_id):
    members = (
        Membership.objects.filter(
            company_id=company_id,
            is_active=True,
            user__is_active=True,
            user__tenantmembership__tenant_id=current_tenant_id(),
            user__tenantmembership__is_active=True,
        )
        .select_related("user", "custom_role")
        .order_by("user__email")
    )
    return [
        m.user for m in members if {"purchasing.read", "purchasing.approve"} <= permissions_for(m)
    ]


def lock_company(actor, company_id, permission):
    require_permission(actor, company_id, permission)
    company = get_object_or_404(Company.objects.select_for_update(), pk=company_id, is_active=True)
    require_permission(actor, company_id, permission)
    return company


def require_enabled(company):
    revision = current_revision(company)
    if not revision or "purchasing" not in revision.payload["modules"]:
        raise PermissionDenied("Purchase requisitions are disabled for this company.")


@transaction.atomic
def save_policy(actor, company_id, approver_ids, required_approvals, expected_version):
    company = lock_company(actor, company_id, "purchasing.configure")
    try:
        ids = sorted({str(UUID(str(value))) for value in approver_ids})
    except (ValueError, TypeError, AttributeError):
        raise ValidationError("Select valid company approvers.") from None
    if not 1 <= required_approvals <= 10 or len(ids) < required_approvals or len(ids) > 50:
        raise ValidationError("Select 1–50 approvers and require 1–10 independent decisions.")
    if set(ids) - {str(user.pk) for user in eligible_approvers(company.pk)}:
        raise ValidationError("Every approver needs active company access and approval permission.")
    policy = ApprovalPolicy.objects.filter(company=company).first()
    if expected_version != (policy.version if policy else 0):
        raise RequisitionConflict("The approval policy changed. Reload before saving.")
    if policy is None:
        policy = ApprovalPolicy(company=company, tenant_id=current_tenant_id())
    else:
        policy.version += 1
    policy.approver_ids, policy.required_approvals, policy.updated_by = (
        ids,
        required_approvals,
        actor,
    )
    policy.full_clean()
    policy.save()
    audit(
        company,
        actor,
        "purchasing.policy_saved",
        policy,
        version=policy.version,
        required_approvals=required_approvals,
        approver_ids=ids,
    )
    return policy


def normalized(values):
    if set(values) - {"title", "purpose", "needed_by", "supplier_id", "work_reference_id", "lines"}:
        raise ValidationError("Unsupported requisition field.")
    result = dict(values)
    for key in ["title", "purpose"]:
        result[key] = str(result.get(key, "")).strip()
    for key in ["needed_by", "supplier_id", "work_reference_id"]:
        result.setdefault(key, None)
    lines = result.get("lines")
    if not isinstance(lines, list) or not 1 <= len(lines) <= 50:
        raise ValidationError({"lines": "Add 1–50 requisition lines."})
    cleaned = []
    for line in lines:
        if not isinstance(line, dict) or set(line) - {"item_id", "quantity", "note"}:
            raise ValidationError({"lines": "Unsupported line field."})
        try:
            quantity = Decimal(str(line.get("quantity")))
            if not quantity.is_finite() or quantity <= 0 or quantity >= Decimal("1e12"):
                raise InvalidOperation
            if quantity != quantity.quantize(Decimal("0.000001")):
                raise InvalidOperation
            item_id = str(UUID(str(line.get("item_id"))))
        except (InvalidOperation, ValueError, TypeError):
            raise ValidationError(
                {"lines": "Use valid items and positive quantities up to six decimal places."}
            ) from None
        cleaned.append(
            {
                "item_id": item_id,
                "quantity": quantity.normalize(),
                "note": str(line.get("note", "")).strip(),
            }
        )
    if len({line["item_id"] for line in cleaned}) != len(cleaned):
        raise ValidationError({"lines": "Combine duplicate items into a single line."})
    result["lines"] = cleaned
    return result


def validate_references(actor, company, values):
    require_permission(actor, company.pk, "catalog.read")
    items = {
        str(item.pk): item
        for item in Item.objects.filter(
            company=company,
            pk__in=[line["item_id"] for line in values["lines"]],
            is_active=True,
            base_unit__is_active=True,
        ).select_related("base_unit")
    }
    for line in values["lines"]:
        item = items.get(line["item_id"])
        if item is None:
            raise ValidationError({"lines": "Select active items and units in this company."})
        if line["quantity"] != line["quantity"].quantize(
            Decimal(1).scaleb(-item.base_unit.decimal_places)
        ):
            raise ValidationError(
                {"lines": f"{item.code} allows {item.base_unit.decimal_places} decimal places."}
            )
        if len(line["note"]) > 500:
            raise ValidationError({"lines": "Line notes must be at most 500 characters."})
    supplier = work = None
    if values.get("supplier_id"):
        require_permission(actor, company.pk, "partners.read")
        supplier = Partner.objects.filter(
            company=company, pk=values["supplier_id"], is_active=True, is_supplier=True
        ).first()
        if supplier is None:
            raise ValidationError({"supplier_id": "Select an active supplier in this company."})
    if values.get("work_reference_id"):
        require_permission(actor, company.pk, "work.read")
        work = WorkReference.objects.filter(company=company, pk=values["work_reference_id"]).first()
        if work is None:
            raise ValidationError({"work_reference_id": "Select a work reference in this company."})
    return items, supplier, work


def may_manage(actor, requisition):
    grants = permissions_for(require_permission(actor, requisition.company_id, "purchasing.read"))
    if "purchasing.manage" not in grants and not (
        requisition.created_by_id == actor.pk and "purchasing.create" in grants
    ):
        raise PermissionDenied(
            "Only the requester or a requisition manager can change this document."
        )


def check_version(record, expected_version):
    if record.version != expected_version:
        raise RequisitionConflict()


@transaction.atomic
def save_requisition(
    actor, company_id, values, *, client_token=None, record_id=None, expected_version=None
):
    company = lock_company(
        actor, company_id, "purchasing.read" if record_id else "purchasing.create"
    )
    require_permission(actor, company_id, "purchasing.read")
    values = normalized(values)
    creation_hash = hashlib.sha256(
        json.dumps({**values, "actor": str(actor.pk)}, sort_keys=True, default=str).encode()
    ).hexdigest()
    if not record_id:
        if not client_token:
            raise ValidationError("A client token is required for safe retries.")
        existing = Requisition.objects.filter(company=company, client_token=client_token).first()
        if existing:
            if existing.creation_hash != creation_hash or existing.created_by_id != actor.pk:
                raise RequisitionConflict(
                    "This request token was already used with different content."
                )
            return existing, False
    record = (
        get_object_or_404(Requisition.objects, company=company, pk=record_id)
        if record_id
        else Requisition(
            company=company,
            tenant_id=current_tenant_id(),
            created_by=actor,
            client_token=client_token,
            creation_hash=creation_hash,
        )
    )
    if record_id:
        may_manage(actor, record)
        check_version(record, expected_version)
        if record.status != Requisition.Status.DRAFT:
            raise RequisitionConflict(
                "Submitted documents are immutable. Create a new draft for changes."
            )
        record.version += 1
    require_enabled(company)
    items, supplier, work = validate_references(actor, company, values)
    record.title, record.purpose, record.needed_by = (
        values["title"],
        values["purpose"],
        values["needed_by"],
    )
    record.supplier, record.work_reference, record.updated_by = supplier, work, actor
    record.full_clean(exclude=["policy_snapshot", "supplier_snapshot", "work_snapshot"])
    record.save()
    record.lines.all().delete()
    for position, line in enumerate(values["lines"], start=1):
        item = items[line["item_id"]]
        RequisitionLine.objects.create(
            company=company,
            requisition=record,
            position=position,
            item=item,
            unit=item.base_unit,
            quantity=line["quantity"],
            note=line["note"],
        )
    audit(
        company,
        actor,
        f"purchasing.requisition_{'updated' if record_id else 'created'}",
        record,
        version=record.version,
    )
    return record, not bool(record_id)


@transaction.atomic
def submit_requisition(actor, company_id, record_id, expected_version):
    company = lock_company(actor, company_id, "purchasing.read")
    record = get_object_or_404(Requisition.objects, company=company, pk=record_id)
    may_manage(actor, record)
    check_version(record, expected_version)
    if record.status != Requisition.Status.DRAFT:
        raise RequisitionConflict("Only a draft can be submitted.")
    require_enabled(company)
    lines = list(record.lines.select_related("item", "unit"))
    values = normalized(
        {
            "title": record.title,
            "lines": [
                {"item_id": str(line.item_id), "quantity": line.quantity, "note": line.note}
                for line in lines
            ],
            "supplier_id": record.supplier_id,
            "work_reference_id": record.work_reference_id,
        }
    )
    items, supplier, work = validate_references(actor, company, values)
    policy = ApprovalPolicy.objects.filter(company=company).first()
    eligible = {str(user.pk) for user in eligible_approvers(company.pk)} - {
        str(actor.pk),
        str(record.created_by_id),
    }
    if (
        policy is None
        or len(eligible.intersection(policy.approver_ids)) < policy.required_approvals
    ):
        raise ValidationError("Configure enough active independent approvers before submitting.")
    record.policy = policy
    record.policy_snapshot = {
        "version": policy.version,
        "approver_ids": list(policy.approver_ids),
        "required_approvals": policy.required_approvals,
    }
    record.supplier_snapshot = {"code": supplier.code, "name": supplier.name} if supplier else {}
    record.work_snapshot = {"code": work.code, "title": work.title} if work else {}
    for line in lines:
        item = items[str(line.item_id)]
        line.snapshot = {
            "item_code": item.code,
            "item_name": item.name,
            "kind": item.kind,
            "unit_code": item.base_unit.code,
            "unit_name": item.base_unit.name,
            "decimal_places": item.base_unit.decimal_places,
        }
        line.save(update_fields=["snapshot"])
    year = timezone.now().astimezone(ZoneInfo(company.timezone)).year
    sequence, _ = NumberSequence.objects.get_or_create(company=company, year=year)
    sequence.value += 1
    sequence.save(update_fields=["value"])
    record.number = f"PR-{year}-{sequence.value:06d}"
    record.status = Requisition.Status.SUBMITTED
    record.submitted_by = record.updated_by = actor
    record.submitted_at = timezone.now()
    record.version += 1
    record.save()
    audit(
        company,
        actor,
        "purchasing.requisition_submitted",
        record,
        number=record.number,
        policy_version=policy.version,
        version=record.version,
    )
    return record


@transaction.atomic
def decide_requisition(actor, company_id, record_id, expected_version, approved, note=""):
    company = lock_company(actor, company_id, "purchasing.approve")
    require_permission(actor, company_id, "purchasing.read")
    record = get_object_or_404(Requisition.objects, company=company, pk=record_id)
    check_version(record, expected_version)
    if record.status != Requisition.Status.SUBMITTED:
        raise RequisitionConflict("Only a requisition awaiting approval can receive decisions.")
    if actor.pk in {record.created_by_id, record.submitted_by_id}:
        raise PermissionDenied("Requesters and submitters cannot approve their own requisitions.")
    if str(actor.pk) not in record.policy_snapshot.get("approver_ids", []):
        raise PermissionDenied("You are not an approver in this document’s saved approval policy.")
    if ApprovalDecision.objects.filter(requisition=record, actor=actor).exists():
        raise RequisitionConflict("Your decision has already been recorded.")
    note = note.strip()
    if len(note) > 1000 or (not approved and not note):
        raise ValidationError("A rejection requires a reason of at most 1000 characters.")
    ApprovalDecision.objects.create(
        company=company, requisition=record, actor=actor, approved=approved, note=note
    )
    if not approved:
        record.status = Requisition.Status.REJECTED
    elif (
        record.decisions.filter(approved=True).count()
        >= record.policy_snapshot["required_approvals"]
    ):
        record.status = Requisition.Status.APPROVED
    record.version += 1
    record.updated_by = actor
    record.save()
    audit(
        company,
        actor,
        "purchasing.requisition_approved" if approved else "purchasing.requisition_rejected",
        record,
        version=record.version,
        status=record.status,
        note=note,
    )
    return record


@transaction.atomic
def cancel_requisition(actor, company_id, record_id, expected_version, note):
    company = lock_company(actor, company_id, "purchasing.read")
    record = get_object_or_404(Requisition.objects, company=company, pk=record_id)
    may_manage(actor, record)
    check_version(record, expected_version)
    if record.status not in {Requisition.Status.DRAFT, Requisition.Status.SUBMITTED}:
        raise RequisitionConflict(
            "Only drafts and requisitions awaiting approval can be cancelled."
        )
    if not note.strip() or len(note) > 1000:
        raise ValidationError("Give a cancellation reason of at most 1000 characters.")
    record.status, record.updated_by = Requisition.Status.CANCELLED, actor
    record.cancellation_reason = note.strip()
    record.version += 1
    record.save()
    audit(
        company,
        actor,
        "purchasing.requisition_cancelled",
        record,
        note=note.strip(),
        version=record.version,
    )
    return record
