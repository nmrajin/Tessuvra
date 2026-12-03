"""Append-only stock commands with optional transactional valuation and ledger posting."""

from collections import defaultdict
from decimal import Decimal
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone

from accounting.payables import check_source_reversal, return_bill
from accounting.valuation import post_stock, require_reversible_cost
from foundation.access import require_permission
from foundation.services import audit
from masters.models import Item

from .fulfillment import balance, decimal_value, enabled, fingerprint, number
from .models import GoodsReceipt, StockDocument, StockDocumentLine, StockMovement, Warehouse
from .services import RequisitionConflict, check_version, lock_company, require_enabled

GRANTS = {
    "transfer": "inventory.transfer",
    "issue": "inventory.issue",
    "supplier_return": "purchasing.return",
}
COUNTERS = {"transfer": "ST", "issue": "SI", "supplier_return": "SR"}


def returned_quantities(receipt_id):
    return {
        str(row["receipt_line_id"]): row["quantity"]
        for row in StockDocumentLine.objects.filter(
            receipt_id=receipt_id, document__reversed_at__isnull=True
        )
        .values("receipt_line_id")
        .annotate(quantity=Sum("quantity"))
    }


def customer_return_quantities(dispatch_id, *, exclude=None):
    return dict(
        StockDocumentLine.objects.filter(
            dispatch_line__document_id=dispatch_id,
            document__reversed_at__isnull=True,
        )
        .exclude(document_id=exclude)
        .values("dispatch_line_id")
        .annotate(total=Sum("quantity"))
        .order_by()
        .values_list("dispatch_line_id", "total")
    )


def available_stock(company_id, warehouse_id, item_id):
    from sales.reservations import stock_reservations

    return balance(company_id, warehouse_id, item_id) - stock_reservations(
        company_id, warehouse_id, item_id
    )


def verify_available(company_id, quantities, reservation_usage=None):
    reservation_usage = reservation_usage or {}
    for (warehouse_id, item_id), quantity in quantities.items():
        covered = reservation_usage.get((warehouse_id, item_id), Decimal(0))
        if available_stock(company_id, warehouse_id, item_id) < quantity - covered:
            raise RequisitionConflict("Insufficient stock. Check on-hand and reserved quantities.")


def identifier(value):
    try:
        return str(UUID(str(value))) if value else None
    except (ValueError, TypeError, AttributeError):
        raise ValidationError("Select valid stock references.") from None


def append_document_line(
    actor,
    document,
    position,
    direction,
    warehouse,
    item,
    unit,
    quantity,
    snapshot,
    *,
    receipt_line=None,
    dispatch_line=None,
):
    entry = StockDocumentLine.objects.create(
        company=document.company,
        document=document,
        document_kind=document.kind,
        position=position,
        direction=direction,
        warehouse=warehouse,
        item=item,
        unit=unit,
        quantity=quantity,
        snapshot=snapshot,
        receipt_id=document.receipt_id,
        receipt_line=receipt_line,
        dispatch_line=dispatch_line,
    )
    StockMovement.objects.create(
        company=document.company,
        document_line=entry,
        warehouse=warehouse,
        item=item,
        unit=unit,
        kind="stock_" + direction,
        quantity=Decimal(quantity) * (-1 if direction == "out" else 1),
        actor=actor,
    )


def post_customer_return(actor, company, dispatch, lines, quantities, reference, note, digest):
    """Post stock inside the locked customer credit command."""
    require_permission(actor, company.pk, "inventory.read")
    enabled(company, "inventory")
    previous = customer_return_quantities(dispatch.pk)
    for line in lines:
        if not line.warehouse.is_active:
            raise ValidationError("Reactivate the dispatch warehouse before restocking.")
        quantity = quantities[line.pk]
        if quantity != quantity.quantize(Decimal(1).scaleb(-line.unit.decimal_places)):
            raise ValidationError(
                f"{line.item.code} allows {line.unit.decimal_places} decimal places."
            )
        if quantity + previous.get(line.pk, Decimal(0)) > line.quantity:
            raise RequisitionConflict(
                "Return quantities cannot exceed the remaining dispatched stock."
            )
    row = StockDocument.objects.create(
        company=company,
        kind=StockDocument.Kind.CUSTOMER_RETURN,
        number=number(company, "CU"),
        client_token=uuid4(),
        creation_hash=digest,
        reason=note,
        reference=reference,
        created_by=actor,
    )
    for position, line in enumerate(lines, 1):
        append_document_line(
            actor,
            row,
            position,
            "in",
            line.warehouse,
            line.item,
            line.unit,
            quantities[line.pk],
            line.snapshot,
            dispatch_line=line,
        )
    post_stock(actor, company, row)
    audit(company, actor, "inventory.document_posted", row, kind=row.kind, number=row.number)
    return row, previous


@transaction.atomic
def post_document(
    actor,
    company_id,
    kind,
    client_token,
    lines,
    reason,
    source_warehouse_id=None,
    destination_warehouse_id=None,
    receipt_id=None,
    receipt_version=None,
    reference="",
    *,
    reservation_usage=None,
    import_token=None,
):
    if kind not in GRANTS:
        raise ValidationError("Select a supported stock operation.")
    company = lock_company(actor, company_id, GRANTS[kind])
    require_permission(actor, company_id, "inventory.read")
    if kind == "supplier_return":
        require_permission(actor, company_id, "purchasing.read")
    else:
        require_permission(actor, company_id, "catalog.read")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
        raise ValidationError("Give a stock movement reason up to 1000 characters.")
    if not isinstance(reference, str) or len(reference) > 160:
        raise ValidationError("References allow up to 160 characters.")
    if not isinstance(lines, list) or not 1 <= len(lines) <= 50:
        raise ValidationError("Supply 1–50 distinct stock lines.")
    source_warehouse_id, destination_warehouse_id, receipt_id = map(
        identifier, [source_warehouse_id, destination_warehouse_id, receipt_id]
    )
    line_key = "receipt_line_id" if kind == "supplier_return" else "item_id"
    quantities = {}
    for line in lines:
        if not isinstance(line, dict) or set(line) != {line_key, "quantity"}:
            raise ValidationError("Supply only the item or receipt line and its quantity.")
        key = identifier(line[line_key])
        if not key or key in quantities:
            raise ValidationError("Each stock item or receipt line must appear once.")
        quantities[key] = format(decimal_value(line["quantity"], 6, Decimal("1e12")), ".6f")
    digest = fingerprint(
        actor,
        {
            "kind": kind,
            "source": source_warehouse_id,
            "destination": destination_warehouse_id,
            "receipt": receipt_id,
            "lines": quantities,
            "reason": reason.strip(),
            "reference": reference.strip(),
        },
    )
    existing = StockDocument.objects.filter(company=company, client_token=client_token).first()
    if existing:
        if existing.creation_hash != digest:
            raise RequisitionConflict("This stock token was already used with different content.")
        return existing, False
    enabled(company, "inventory")
    receipt = None
    if kind == "supplier_return":
        require_enabled(company)
        if source_warehouse_id or destination_warehouse_id or not receipt_id:
            raise ValidationError("Supplier returns use the original receipt warehouse.")
        receipt = get_object_or_404(
            GoodsReceipt.objects.select_related("warehouse"), company=company, pk=receipt_id
        )
        check_version(receipt, receipt_version)
        if receipt.reversed_at or not receipt.warehouse_id:
            raise RequisitionConflict("Return stock from a posted goods receipt.")
        return_bill(company_id, receipt)
        source = receipt.warehouse
        selected = list(
            receipt.lines.filter(pk__in=quantities).select_related("item", "unit", "order_line")
        )
        if len(selected) != len(quantities) or any(line.item.kind != "stock" for line in selected):
            raise ValidationError("Select stock lines from this receipt.")
        returned = returned_quantities(receipt.pk)
        for line in selected:
            if (
                Decimal(quantities[str(line.pk)]) + returned.get(str(line.pk), Decimal(0))
                > line.quantity
            ):
                raise ValidationError(
                    "Return quantities cannot exceed the unreturned receipt quantity."
                )
        items = [
            (line.item, line.unit, quantities[str(line.pk)], line, line.order_line.snapshot)
            for line in selected
        ]
    else:
        if receipt_id or receipt_version is not None:
            raise ValidationError("Only supplier returns reference a receipt.")
        source = get_object_or_404(Warehouse.objects, company=company, pk=source_warehouse_id)
        selected = list(
            Item.objects.filter(company=company, pk__in=quantities).select_related("base_unit")
        )
        if len(selected) != len(quantities) or any(item.kind != "stock" for item in selected):
            raise ValidationError("Select stock items from this company.")
        items = [
            (
                item,
                item.base_unit,
                quantities[str(item.pk)],
                None,
                {
                    "item_code": item.code,
                    "item_name": item.name,
                    "unit_code": item.base_unit.code,
                    "unit_name": item.base_unit.name,
                    "decimal_places": item.base_unit.decimal_places,
                    "kind": item.kind,
                },
            )
            for item in selected
        ]
    if not source.is_active:
        raise ValidationError("Reactivate the source warehouse before moving stock.")
    destination = None
    if kind == "transfer":
        destination = get_object_or_404(
            Warehouse.objects, company=company, pk=destination_warehouse_id, is_active=True
        )
        if source.pk == destination.pk:
            raise ValidationError("Choose two different warehouses.")
    elif destination_warehouse_id:
        raise ValidationError("Only transfers use a destination warehouse.")
    required = defaultdict(Decimal)
    for item, unit, quantity, _, _ in items:
        if not item.is_active or not unit.is_active:
            raise ValidationError("Archived items or units cannot create new stock documents.")
        amount = Decimal(quantity)
        if amount != amount.quantize(Decimal(1).scaleb(-unit.decimal_places)):
            raise ValidationError(f"{item.code} allows {unit.decimal_places} decimal places.")
        required[(source.pk, item.pk)] += amount
    verify_available(company.pk, required, reservation_usage)
    row = StockDocument.objects.create(
        company=company,
        kind=kind,
        number=number(company, COUNTERS[kind]),
        client_token=client_token,
        creation_hash=digest,
        reason=reason.strip(),
        reference=reference.strip(),
        receipt=receipt,
        created_by=actor,
        import_token=import_token,
    )
    position = 0
    for item, unit, quantity, receipt_line, snapshot in items:
        for direction, warehouse in [("out", source)] + (
            [("in", destination)] if destination else []
        ):
            position += 1
            append_document_line(
                actor,
                row,
                position,
                direction,
                warehouse,
                item,
                unit,
                quantity,
                snapshot,
                receipt_line=receipt_line,
            )
    post_stock(actor, company, row)
    if receipt:
        receipt.version += 1
        receipt.save(update_fields=["version"])
    audit(
        company,
        actor,
        "inventory.document_posted",
        row,
        kind=kind,
        number=row.number,
        receipt=str(receipt.pk) if receipt else None,
    )
    return row, True


@transaction.atomic
def reverse_document(actor, company_id, record_id, version, note):
    from accounting.receivables import check_stock_return_reversal
    from sales.models import SalesFulfillment

    from .stock_corrections import check_correction_reversal

    company = lock_company(actor, company_id, "inventory.reverse")
    require_permission(actor, company_id, "inventory.read")
    row = get_object_or_404(
        StockDocument.objects.select_related("receipt"), company=company, pk=record_id
    )
    if SalesFulfillment.objects.filter(
        company=company, stock_document=row, status=SalesFulfillment.Status.POSTED
    ).exists():
        raise RequisitionConflict("Reverse this issue from its sales fulfillment.")
    if row.kind == "supplier_return":
        require_permission(actor, company_id, "purchasing.read")
    if row.kind == StockDocument.Kind.CUSTOMER_RETURN:
        check_stock_return_reversal(company, row)
    if row.kind == StockDocument.Kind.ISSUE and customer_return_quantities(row.pk):
        raise RequisitionConflict("Reverse customer returns before correcting the dispatch.")
    check_version(row, version)
    if row.reversed_at:
        raise RequisitionConflict("This stock document has already been reversed.")
    if not note.strip() or len(note) > 1000:
        raise ValidationError("Give a reversal reason up to 1000 characters.")
    if row.kind in ("opening", "count"):
        check_correction_reversal(row)
    require_reversible_cost(company, row)
    entries = list(row.entries.select_related("warehouse"))
    required = defaultdict(Decimal)
    for entry in entries:
        if entry.direction == "in":
            required[(entry.warehouse_id, entry.item_id)] += entry.quantity
        elif not entry.warehouse.is_active:
            raise ValidationError("Reactivate the warehouse before restoring stock.")
    verify_available(company.pk, required)
    for entry in entries:
        direction = "out" if entry.direction == "in" else "in"
        StockMovement.objects.create(
            company=company,
            document_line=entry,
            warehouse_id=entry.warehouse_id,
            item_id=entry.item_id,
            unit_id=entry.unit_id,
            kind="undo_" + direction,
            quantity=entry.quantity * (-1 if direction == "out" else 1),
            actor=actor,
        )
    check_source_reversal(company, stock_return=row)
    post_stock(actor, company, row, reversal=True)
    row.reversed_at, row.reversed_by, row.reversal_reason = timezone.now(), actor, note.strip()
    row.version += 1
    row.save()
    if row.receipt:
        row.receipt.version += 1
        row.receipt.save(update_fields=["version"])
    audit(
        company, actor, "inventory.document_reversed", row, version=row.version, note=note.strip()
    )
    return row
