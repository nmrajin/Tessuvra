"""Draft requisition CSV import built on the single-record requisition command."""

from decimal import Decimal, InvalidOperation, localcontext

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404

from foundation.access import require_permission
from foundation.models import Company, WorkReference
from masters.models import Item, Partner

from .models import Requisition
from .services import lock_company, require_enabled, save_requisition

MAX_REQUISITION_IMPORT = 50


def line_quantity(raw, item):
    """Parse a positive quantity within six decimals and the item's unit precision."""
    try:
        with localcontext() as context:
            context.prec = 50
            quantity = Decimal(str(raw).strip())
            if not quantity.is_finite() or quantity <= 0 or quantity >= Decimal("1e12"):
                raise InvalidOperation
            if quantity != quantity.quantize(Decimal("0.000001")):
                raise InvalidOperation
            if item and quantity != quantity.quantize(
                Decimal(1).scaleb(-item.base_unit.decimal_places)
            ):
                return None, [f"{item.code} allows {item.base_unit.decimal_places} decimal places."]
    except (InvalidOperation, ValueError, TypeError):
        return None, ["Enter a positive quantity up to six decimal places."]
    return quantity, []


def plan_requisition_lines(company, rows, check_active=True):
    """Resolve item codes and validate quantities for numbered rows without writing."""
    wanted = {str(row.get("item_code") or "").strip().lower() for _, row in rows}
    filters = {"is_active": True, "base_unit__is_active": True} if check_active else {}
    items = {
        found.code.lower(): found
        for found in Item.objects.annotate(folded=Lower("code"))
        .filter(company=company, folded__in=wanted, **filters)
        .select_related("base_unit")
    }
    results, lines, seen = [], [], set()
    for line, row in rows:
        errors = []
        raw = str(row.get("item_code") or "").strip()
        item = items.get(raw.lower())
        if not raw:
            errors.append("Enter an item code.")
        elif not item:
            errors.append("Use an active item code with an active unit from this company.")
        elif item.pk in seen:
            errors.append("This item already appears earlier in the file.")
        if item:
            seen.add(item.pk)
        quantity, problems = line_quantity(row.get("quantity"), item)
        errors.extend(problems)
        note = str(row.get("note") or "").strip()
        if len(note) > 500:
            errors.append("Line notes must be at most 500 characters.")
        results.append(
            {
                "line": line,
                "item_code": item.code if item else raw,
                "item_name": item.name if item else "",
                "unit_code": item.base_unit.code if item else "",
                "quantity": format(quantity.normalize(), "f") if quantity is not None else None,
                "note": note,
                "errors": errors,
            }
        )
        if not errors:
            lines.append({"item_id": str(item.pk), "quantity": format(quantity, "f"), "note": note})
    return results, lines


def header_issues(actor, company, header):
    """Check the optional supplier and work reference the way draft creation does."""
    issues = []
    if header.get("supplier_id"):
        require_permission(actor, company.pk, "partners.read")
        if not Partner.objects.filter(
            company=company, pk=header["supplier_id"], is_active=True, is_supplier=True
        ).exists():
            issues.append("Select an active supplier in this company.")
    if header.get("work_reference_id"):
        require_permission(actor, company.pk, "work.read")
        if not WorkReference.objects.filter(
            company=company, pk=header["work_reference_id"]
        ).exists():
            issues.append("Select a work reference in this company.")
    return issues


def preview_requisition_lines(actor, company_id, header, rows):
    """Report per-row and header problems for a requisition file without writing."""
    for permission in ("purchasing.create", "purchasing.read", "catalog.read"):
        require_permission(actor, company_id, permission)
    company = get_object_or_404(Company.objects, pk=company_id, is_active=True)
    require_enabled(company)
    results, _ = plan_requisition_lines(company, rows)
    return {"lines": results, "header_errors": header_issues(actor, company, header)}


@transaction.atomic
def import_requisition(actor, company_id, client_token, header, rows):
    """Create one draft requisition from item codes through the ordinary draft command."""
    company = lock_company(actor, company_id, "purchasing.create")
    for permission in ("purchasing.read", "catalog.read"):
        require_permission(actor, company_id, permission)
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_REQUISITION_IMPORT:
        raise ValidationError(f"Supply 1 to {MAX_REQUISITION_IMPORT} requisition lines.")
    replay = Requisition.objects.filter(company=company, client_token=client_token).exists()
    results, lines = plan_requisition_lines(company, list(enumerate(rows, 1)), not replay)
    failed = [result for result in results if result["errors"]]
    if failed:
        messages = [f"Row {r['line']}: {message}" for r in failed for message in r["errors"]]
        if len(messages) > 100:
            messages = [*messages[:100], f"{len(messages) - 100} more problems not shown."]
        raise ValidationError({"rows": messages})
    return save_requisition(
        actor, company_id, {**header, "lines": lines}, client_token=client_token
    )
