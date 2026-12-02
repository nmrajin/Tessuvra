"""Sales order CSV import built on the single-record order confirmation command."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404

from foundation.access import require_permission
from foundation.models import Company
from masters.models import Item, Partner
from purchasing.fulfillment import enabled
from purchasing.imports import line_quantity
from purchasing.services import lock_company

from .models import SalesOrder
from .services import confirm

MAX_SALES_IMPORT = 50
PREVIEW_PERMISSIONS = ("sales.order", "sales.read", "catalog.read", "partners.read")


def line_price(raw):
    """Parse a nonnegative unit price within four decimals."""
    try:
        with localcontext() as context:
            context.prec = 50
            price = Decimal(str(raw).strip())
            if not price.is_finite() or price < 0 or price >= Decimal("1e12"):
                raise InvalidOperation
            if price != price.quantize(Decimal("0.0001")):
                raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError):
        return None, ["Enter a price of zero or more with up to four decimal places."]
    return price, []


def plan_sales_lines(company, rows, check_active=True):
    """Resolve item codes and validate quantities and prices for numbered rows."""
    wanted = {str(row.get("item_code") or "").strip().lower() for _, row in rows}
    filters = {"is_active": True, "base_unit__is_active": True} if check_active else {}
    items = {
        found.code.lower(): found
        for found in Item.objects.annotate(folded=Lower("code"))
        .filter(company=company, folded__in=wanted, **filters)
        .select_related("base_unit")
    }
    results, lines, seen = [], [], set()
    total = Decimal(0)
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
        price, problems = line_price(row.get("unit_price"))
        errors.extend(problems)
        amount = None
        if quantity is not None and price is not None:
            with localcontext() as context:
                context.prec = 48
                amount = (quantity * price).quantize(Decimal(".0001"), rounding=ROUND_HALF_UP)
        results.append(
            {
                "line": line,
                "item_code": item.code if item else raw,
                "item_name": item.name if item else "",
                "unit_code": item.base_unit.code if item else "",
                "quantity": format(quantity.normalize(), "f") if quantity is not None else None,
                "unit_price": format(price, "f") if price is not None else None,
                "amount": format(amount, "f") if amount is not None else None,
                "errors": errors,
            }
        )
        if not errors:
            total += amount
            lines.append(
                {
                    "item_id": str(item.pk),
                    "quantity": format(quantity, "f"),
                    "unit_price": format(price, "f"),
                }
            )
    return results, lines, total


def header_issues(company, header):
    """Check the customer and reference the way order confirmation does."""
    issues = []
    customer = Partner.objects.filter(
        company=company, pk=header["customer_id"], is_active=True, is_customer=True
    ).first()
    if not customer:
        issues.append("Select an active customer in this company.")
    reference = str(header.get("reference") or "").strip().upper()
    if (
        customer
        and reference
        and SalesOrder.objects.filter(
            company=company,
            customer=customer,
            reference=reference,
            status=SalesOrder.Status.CONFIRMED,
        ).exists()
    ):
        issues.append("An active order already uses this customer reference.")
    return issues


def preview_sales_lines(actor, company_id, header, rows):
    """Report per-row and header problems for an order file without writing."""
    for permission in PREVIEW_PERMISSIONS:
        require_permission(actor, company_id, permission)
    company = get_object_or_404(Company.objects, pk=company_id, is_active=True)
    enabled(company, "sales")
    results, _, total = plan_sales_lines(company, rows)
    return {
        "lines": results,
        "header_errors": header_issues(company, header),
        "currency": company.currency,
        "total": format(total, "f"),
    }


@transaction.atomic
def import_sales_order(actor, company_id, client_token, header, rows):
    """Confirm one sales order from item codes through the ordinary command."""
    company = lock_company(actor, company_id, "sales.order")
    for permission in PREVIEW_PERMISSIONS[1:]:
        require_permission(actor, company_id, permission)
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_SALES_IMPORT:
        raise ValidationError(f"Supply 1 to {MAX_SALES_IMPORT} sales lines.")
    replay = SalesOrder.objects.filter(company=company, client_token=client_token).exists()
    results, lines, _ = plan_sales_lines(company, list(enumerate(rows, 1)), not replay)
    failed = [result for result in results if result["errors"]]
    if failed:
        messages = [f"Row {r['line']}: {message}" for r in failed for message in r["errors"]]
        if len(messages) > 100:
            messages = [*messages[:100], f"{len(messages) - 100} more problems not shown."]
        raise ValidationError({"rows": messages})
    return confirm(
        actor,
        company_id,
        header["customer_id"],
        client_token,
        lines,
        reference=header.get("reference", ""),
        note=header.get("note", ""),
    )
