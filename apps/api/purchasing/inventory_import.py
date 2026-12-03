"""Bulk stock transfers and company-use issues from a CSV sheet, posted through post_document."""

from decimal import Decimal, localcontext
from uuid import UUID, uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404

from foundation.access import require_permission
from foundation.models import Company
from foundation.services import audit
from masters.models import Item

from .fulfillment import balance, decimal_value, enabled, fingerprint
from .inventory import GRANTS, post_document
from .models import StockDocument, Warehouse
from .services import RequisitionConflict, lock_company
from .stock_corrections import MAX_OPENING_IMPORT

SOURCE_FIELD = {"transfer": "from_warehouse_code", "issue": "warehouse_code"}
ACTIONS = {"transfer": "inventory.transfers_imported", "issue": "inventory.issues_imported"}
CHUNK = 50
CONFLICT = "This import token was already used with different content."


def plan_rows(company, kind, rows, *, check_state=True):
    """Validate (line, row) pairs against current stock without writing anything.

    Returns (results, plans): one result per row, and one (source, destination, item, quantity)
    plan per valid row. A replay passes check_state=False so later deactivations and stock
    changes do not hide the stored documents.
    """
    source_field = SOURCE_FIELD[kind]
    transfer = kind == "transfer"
    active = {"is_active": True} if check_state else {}

    def folded(row, field):
        return str(row.get(field, "")).strip().lower()

    wanted = {folded(row, source_field) for _, row in rows}
    if transfer:
        wanted |= {folded(row, "to_warehouse_code") for _, row in rows}
    warehouses = {
        found.code.lower(): found
        for found in Warehouse.objects.annotate(folded=Lower("code")).filter(
            company=company, folded__in=wanted, **active
        )
    }
    wanted = {folded(row, "item_code") for _, row in rows}
    items = {
        found.code.lower(): found
        for found in Item.objects.annotate(folded=Lower("code"))
        .filter(
            company=company,
            folded__in=wanted,
            kind="stock",
            **({"is_active": True, "base_unit__is_active": True} if check_state else {}),
        )
        .select_related("base_unit")
    }
    results, plans, seen, used = [], [], set(), {}
    for line, row in rows:
        errors = []
        source = warehouses.get(folded(row, source_field))
        destination = warehouses.get(folded(row, "to_warehouse_code")) if transfer else None
        item = items.get(folded(row, "item_code"))
        if not source:
            errors.append("Use an active source warehouse code from this company.")
        if transfer and not destination:
            errors.append("Use an active destination warehouse code from this company.")
        if transfer and source and destination and source.pk == destination.pk:
            errors.append("Choose two different warehouses.")
        if not item:
            errors.append("Use an active stock item code with an active base unit.")
        quantity = None
        try:
            with localcontext() as context:
                context.prec = 50
                quantity = decimal_value(row.get("quantity"), 6, Decimal("1e12"))
                if item and quantity != quantity.quantize(
                    Decimal(1).scaleb(-item.base_unit.decimal_places)
                ):
                    raise ValidationError(
                        f"{item.code} allows {item.base_unit.decimal_places} decimal places."
                    )
        except ValidationError as error:
            errors.extend(error.messages)
        on_hand = reserved = available = None
        if source and item and (not transfer or destination):
            pair = (source.pk, destination.pk if destination else None, item.pk)
            if pair in seen:
                errors.append(
                    "This warehouse and item already appear earlier in the file."
                    if not transfer
                    else "This warehouse pair and item already appear earlier in the file."
                )
            seen.add(pair)
            if check_state:
                from sales.reservations import stock_reservations

                on_hand = balance(company.pk, source.pk, item.pk)
                reserved = stock_reservations(company.pk, source.pk, item.pk)
                available = on_hand - reserved
                if quantity is not None and not errors:
                    total = used[(source.pk, item.pk)] = (
                        used.get((source.pk, item.pk), Decimal(0)) + quantity
                    )
                    if total > available:
                        errors.append(
                            f"Needs {format(total, 'f')} of {item.code} from {source.code} "
                            f"across the file but only {format(available, 'f')} is available "
                            f"(on hand {format(on_hand, 'f')}, reserved {format(reserved, 'f')})."
                        )
        result = {
            "line": line,
            source_field: source.code if source else str(row.get(source_field)),
            "item_code": item.code if item else str(row.get("item_code")),
            "quantity": format(quantity, ".6f") if quantity is not None else None,
            "on_hand": format(on_hand, ".6f") if on_hand is not None else None,
            "reserved": format(reserved, ".6f") if reserved is not None else None,
            "available": format(available, ".6f") if available is not None else None,
            "errors": errors,
        }
        if transfer:
            result["to_warehouse_code"] = (
                destination.code if destination else str(row.get("to_warehouse_code"))
            )
        results.append(result)
        if not errors:
            plans.append((source, destination, item, quantity))
    return results, plans


def preview_rows(actor, company_id, kind, rows):
    """Report per-row availability and problems for a transfer or issue sheet."""
    for permission in (GRANTS[kind], "inventory.read", "catalog.read"):
        require_permission(actor, company_id, permission)
    company = get_object_or_404(Company.objects, pk=company_id, is_active=True)
    enabled(company, "inventory")
    results, _ = plan_rows(company, kind, rows)
    return results


def document_token(client_token, source, destination, chunk=0):
    key = f"{source.pk}>{destination.pk}" if destination else f"{source.pk}"
    return uuid5(client_token, f"{key}:{chunk}" if chunk else key)


@transaction.atomic
def import_stock_sheet(actor, company_id, kind, client_token, reason, reference, rows):
    """Post sheet rows as one document per warehouse pair (or warehouse), or none, under one lock.

    Returns (documents, created).
    """
    from foundation.models import AuditEvent

    company = lock_company(actor, company_id, GRANTS[kind])
    for permission in ("inventory.read", "catalog.read"):
        require_permission(actor, company_id, permission)
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_OPENING_IMPORT:
        raise ValidationError(f"Import 1 to {MAX_OPENING_IMPORT} stock rows.")
    client_token = UUID(str(client_token))
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
        raise ValidationError("Give a stock movement reason up to 1000 characters.")
    if not isinstance(reference, str) or len(reference) > 160:
        raise ValidationError("References allow up to 160 characters.")
    reason, reference = reason.strip(), reference.strip()
    numbered = list(enumerate(rows, 1))
    docs = StockDocument.objects.filter(company=company, import_token=client_token)
    replay = docs.exists()
    if replay and docs.exclude(kind=kind).exists():
        raise RequisitionConflict(CONFLICT)
    enabled(company, "inventory")
    results, plans = plan_rows(company, kind, numbered, check_state=not replay)
    failed = [result for result in results if result["errors"]]
    if failed and replay:
        raise RequisitionConflict(CONFLICT)
    if failed:
        messages = [f"Row {r['line']}: {message}" for r in failed for message in r["errors"]]
        if len(messages) > 100:
            messages = [*messages[:100], f"{len(messages) - 100} more problems not shown."]
        raise ValidationError({"rows": messages})
    sheet = fingerprint(
        actor,
        {
            "kind": kind,
            "reason": reason,
            "reference": reference,
            "rows": sorted(
                [
                    str(source.pk),
                    str(destination.pk) if destination else "",
                    str(item.pk),
                    format(quantity, ".6f"),
                ]
                for source, destination, item, quantity in plans
            ),
        },
    )
    if replay:
        event = AuditEvent.objects.filter(
            company=company, action=ACTIONS[kind], metadata__import_token=str(client_token)
        ).first()
        if not event or event.metadata.get("sheet") != sheet:
            raise RequisitionConflict(CONFLICT)
        return list(docs.order_by("number")), False
    groups = {}
    for source, destination, item, quantity in plans:
        groups.setdefault((source, destination), []).append((item, quantity))
    posted = []
    for (source, destination), group in groups.items():
        for chunk, start in enumerate(range(0, len(group), CHUNK)):
            lines = [
                {"item_id": str(item.pk), "quantity": format(quantity, "f")}
                for item, quantity in group[start : start + CHUNK]
            ]
            row, _ = post_document(
                actor,
                company_id,
                kind,
                document_token(client_token, source, destination, chunk),
                lines,
                reason,
                source.pk,
                destination.pk if destination else None,
                reference=reference,
                import_token=client_token,
            )
            posted.append(row)
    audit(
        company,
        actor,
        ACTIONS[kind],
        company,
        documents=len(posted),
        rows=len(plans),
        import_token=str(client_token),
        sheet=sheet,
    )
    return posted, True
