"""Purchase orders, receipt posting and compensating stock entries."""

import hashlib
import json
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from uuid import UUID
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from accounting.payables import check_source_reversal
from accounting.valuation import post_stock, require_reversible_cost
from foundation.access import require_permission
from foundation.services import audit, current_revision
from masters.models import Partner

from .models import (
    DocumentCounter,
    GoodsReceipt,
    PurchaseOrder,
    PurchaseOrderLine,
    ReceiptLine,
    Requisition,
    StockDocument,
    StockMovement,
    Warehouse,
)
from .services import RequisitionConflict, check_version, lock_company, require_enabled


def enabled(company, key):
    revision = current_revision(company)
    if not revision or key not in revision.payload["modules"]:
        raise PermissionDenied(f"{key.capitalize()} is disabled for this company.")


def decimal_value(value, places, maximum, *, positive=True):
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or (positive and result == 0) or result >= maximum:
            raise InvalidOperation
        if result != result.quantize(Decimal(1).scaleb(-places)):
            raise InvalidOperation
        return result
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError(
            f"Use a {'positive' if positive else 'nonnegative'} decimal "
            f"with at most {places} decimal places."
        ) from None


def fingerprint(actor, payload):
    return hashlib.sha256(
        json.dumps({"actor": str(actor.pk), **payload}, sort_keys=True, default=str).encode()
    ).hexdigest()


def number(company, kind):
    year = timezone.now().astimezone(ZoneInfo(company.timezone)).year
    counter, _ = DocumentCounter.objects.get_or_create(company=company, kind=kind, year=year)
    counter.value += 1
    counter.save(update_fields=["value"])
    return f"{kind}-{year}-{counter.value:06d}"


def received(order):
    return {
        str(row["order_line_id"]): row["quantity"]
        for row in ReceiptLine.objects.filter(order=order, receipt__reversed_at__isnull=True)
        .values("order_line_id")
        .annotate(quantity=Sum("quantity"))
    }


def balance(company_id, warehouse_id, item_id):
    return StockMovement.objects.filter(
        company_id=company_id, warehouse_id=warehouse_id, item_id=item_id
    ).aggregate(total=Sum("quantity"))["total"] or Decimal(0)


@transaction.atomic
def save_warehouse(actor, company_id, values, record_id=None, expected_version=None):
    company = lock_company(actor, company_id, "inventory.manage")
    if set(values) - {"code", "name", "is_active"}:
        raise ValidationError("Unsupported warehouse field.")
    code, name = values["code"].strip().upper(), values["name"].strip()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,31}", code):
        raise ValidationError(
            "Use a stable warehouse code of 1–32 letters, digits, dots, underscores or hyphens."
        )
    row = (
        get_object_or_404(Warehouse.objects, pk=record_id, company=company)
        if record_id
        else Warehouse(company=company)
    )
    if record_id:
        check_version(row, expected_version)
        if row.code != code:
            raise ValidationError("Warehouse codes are fixed after creation.")
        row.version += 1
    row.code, row.name, row.is_active, row.updated_by = (
        code,
        name,
        values.get("is_active", row.is_active),
        actor,
    )
    if (
        not row.is_active
        and StockMovement.objects.filter(warehouse=row)
        .values("item_id")
        .annotate(total=Sum("quantity"))
        .exclude(total=0)
        .exists()
    ):
        raise ValidationError("A warehouse with stock cannot be archived.")
    row.full_clean()
    row.save()
    audit(
        company,
        actor,
        "inventory.warehouse_saved",
        row,
        version=row.version,
        is_active=row.is_active,
    )
    return row


@transaction.atomic
def issue_order(actor, company_id, requisition_id, version, supplier_id, prices, note=""):
    company = lock_company(actor, company_id, "purchasing.order")
    require_permission(actor, company_id, "purchasing.read")
    require_permission(actor, company_id, "partners.read")
    requisition = get_object_or_404(Requisition.objects, company=company, pk=requisition_id)
    if not isinstance(prices, list) or not 1 <= len(prices) <= 50 or len(note) > 1000:
        raise ValidationError(
            "Supply a price for every requisition line and a note up to 1000 characters."
        )
    normalized = {}
    for price in prices:
        if set(price) != {"line_id", "unit_price"}:
            raise ValidationError("Unsupported order price field.")
        try:
            key = str(UUID(str(price["line_id"])))
        except (ValueError, TypeError):
            raise ValidationError("Select valid requisition lines.") from None
        if key in normalized:
            raise ValidationError("Each requisition line must appear once.")
        normalized[key] = format(
            decimal_value(price["unit_price"], 4, Decimal("1e12"), positive=False), ".4f"
        )
    digest = fingerprint(
        actor,
        {
            "requisition_id": str(requisition.pk),
            "supplier_id": str(supplier_id),
            "prices": normalized,
            "note": note.strip(),
        },
    )
    existing = PurchaseOrder.objects.filter(requisition=requisition).first()
    if existing:
        if existing.creation_hash != digest:
            raise RequisitionConflict(
                f"This requisition already has purchase order {existing.number}. "
                "Open it from Purchase orders."
            )
        return existing, False
    check_version(requisition, version)
    require_enabled(company)
    if requisition.status != "approved":
        raise ValidationError("Only an approved requisition can become a purchase order.")
    supplier = get_object_or_404(
        Partner.objects, company=company, pk=supplier_id, is_active=True, is_supplier=True
    )
    lines = list(requisition.lines.select_related("item", "unit"))
    if set(normalized) != {str(line.pk) for line in lines}:
        raise ValidationError("Provide exactly one price for each approved line.")
    if any(not line.item.is_active or not line.unit.is_active for line in lines):
        raise ValidationError("Archived items or units cannot be ordered.")
    with localcontext() as context:
        context.prec = 40
        amounts = [
            (line.quantity * Decimal(normalized[str(line.pk)])).quantize(
                Decimal(".0001"), rounding=ROUND_HALF_UP
            )
            for line in lines
        ]
        total = sum(amounts, Decimal(0))
    row = PurchaseOrder.objects.create(
        company=company,
        requisition=requisition,
        number=number(company, "PO"),
        supplier=supplier,
        supplier_snapshot={
            "code": supplier.code,
            "name": supplier.name,
            "address": supplier.address,
        },
        currency=company.currency,
        total=total,
        note=note.strip(),
        creation_hash=digest,
        created_by=actor,
    )
    for line, amount in zip(lines, amounts, strict=True):
        PurchaseOrderLine.objects.create(
            company=company,
            order=row,
            requisition=requisition,
            requisition_line=line,
            item=line.item,
            unit=line.unit,
            position=line.position,
            quantity=line.quantity,
            unit_price=normalized[str(line.pk)],
            amount=amount,
            snapshot=line.snapshot,
        )
    audit(
        company,
        actor,
        "purchasing.order_issued",
        row,
        number=row.number,
        requisition=str(requisition.pk),
        total=str(total),
        currency=row.currency,
    )
    return row, True


@transaction.atomic
def cancel_order(actor, company_id, record_id, version, note):
    company = lock_company(actor, company_id, "purchasing.order")
    require_permission(actor, company_id, "purchasing.read")
    row = get_object_or_404(PurchaseOrder.objects, company=company, pk=record_id)
    check_version(row, version)
    if row.status != "issued" or row.receipts.filter(reversed_at__isnull=True).exists():
        raise RequisitionConflict("Only an issued order with no active receipts can be cancelled.")
    if not note.strip() or len(note) > 1000:
        raise ValidationError("Give a cancellation reason up to 1000 characters.")
    row.status, row.cancellation_reason = "cancelled", note.strip()
    row.version += 1
    row.save()
    audit(company, actor, "purchasing.order_cancelled", row, note=note.strip(), version=row.version)
    return row


@transaction.atomic
def post_receipt(actor, company_id, order_id, version, client_token, warehouse_id, lines, note=""):
    company = lock_company(actor, company_id, "purchasing.receive")
    require_permission(actor, company_id, "purchasing.read")
    order = get_object_or_404(PurchaseOrder.objects, company=company, pk=order_id)
    if not isinstance(lines, list) or not 1 <= len(lines) <= 50 or len(note) > 1000:
        raise ValidationError("Receive 1–50 distinct order lines; notes allow 1000 characters.")
    requested = {}
    for line in lines:
        if set(line) != {"line_id", "quantity"}:
            raise ValidationError("Unsupported receipt line field.")
        try:
            key = str(UUID(str(line["line_id"])))
        except (ValueError, TypeError):
            raise ValidationError("Select valid order lines.") from None
        if key in requested:
            raise ValidationError("Each order line may appear once per receipt.")
        requested[key] = format(decimal_value(line["quantity"], 6, Decimal("1e12")), ".6f")
    digest = fingerprint(
        actor,
        {
            "order_id": str(order.pk),
            "warehouse_id": str(warehouse_id) if warehouse_id else None,
            "lines": requested,
            "note": note.strip(),
        },
    )
    existing = GoodsReceipt.objects.filter(company=company, client_token=client_token).first()
    if existing:
        if existing.creation_hash != digest:
            raise RequisitionConflict("The receipt token was already used with different content.")
        return existing, False
    check_version(order, version)
    require_enabled(company)
    if order.status != "issued":
        raise RequisitionConflict("Cancelled orders cannot receive goods or services.")
    selected = list(order.lines.filter(pk__in=requested).select_related("item", "unit"))
    if len(selected) != len(requested):
        raise ValidationError("Select lines from this company’s purchase order.")
    has_stock = any(line.item.kind == "stock" for line in selected)
    warehouse = None
    if has_stock:
        enabled(company, "inventory")
        require_permission(actor, company_id, "inventory.read")
        warehouse = get_object_or_404(
            Warehouse.objects, company=company, pk=warehouse_id, is_active=True
        )
    elif warehouse_id:
        raise ValidationError("Service-only receipts do not use a warehouse.")
    totals = received(order)
    for line in selected:
        quantity = Decimal(requested[str(line.pk)])
        if not line.item.is_active or not line.unit.is_active:
            raise ValidationError("Archived items or units cannot receive new quantities.")
        if quantity != quantity.quantize(Decimal(1).scaleb(-line.unit.decimal_places)):
            raise ValidationError(
                f"{line.snapshot['item_code']} allows {line.unit.decimal_places} decimal places."
            )
        if quantity + totals.get(str(line.pk), Decimal(0)) > line.quantity:
            raise ValidationError(
                "Receiving more than the outstanding order quantity is not allowed."
            )
    row = GoodsReceipt.objects.create(
        company=company,
        order=order,
        warehouse=warehouse,
        number=number(company, "GR"),
        client_token=client_token,
        creation_hash=digest,
        note=note.strip(),
        created_by=actor,
    )
    for line in selected:
        received_line = ReceiptLine.objects.create(
            company=company,
            receipt=row,
            order=order,
            order_line=line,
            warehouse=warehouse,
            item=line.item,
            unit=line.unit,
            quantity=requested[str(line.pk)],
        )
        if line.item.kind == "stock":
            StockMovement.objects.create(
                company=company,
                receipt_line=received_line,
                warehouse=warehouse,
                item=line.item,
                unit=line.unit,
                quantity=received_line.quantity,
                kind="receipt",
                actor=actor,
            )
    post_stock(actor, company, row, receipt=True)
    order.version += 1
    order.save(update_fields=["version"])
    audit(
        company,
        actor,
        "purchasing.receipt_posted",
        row,
        number=row.number,
        order=str(order.pk),
        order_version=order.version,
    )
    return row, True


@transaction.atomic
def reverse_receipt(actor, company_id, record_id, version, order_version, note):
    company = lock_company(actor, company_id, "purchasing.reverse")
    require_permission(actor, company_id, "purchasing.read")
    row = get_object_or_404(
        GoodsReceipt.objects.select_related("order"), company=company, pk=record_id
    )
    check_version(row, version)
    check_version(row.order, order_version)
    if row.reversed_at:
        raise RequisitionConflict("This receipt has already been reversed.")
    if StockDocument.objects.filter(receipt=row, reversed_at__isnull=True).exists():
        raise RequisitionConflict("Reverse active supplier returns before reversing this receipt.")
    if not note.strip() or len(note) > 1000:
        raise ValidationError("Give a reversal reason up to 1000 characters.")
    if row.lines.filter(warehouse__isnull=False, item__kind="stock").exists():
        require_reversible_cost(company, row, receipt=True)
    from .inventory import available_stock

    for movement in StockMovement.objects.filter(
        receipt_line__receipt=row, kind="receipt"
    ).select_related("receipt_line"):
        if available_stock(company_id, movement.warehouse_id, movement.item_id) < movement.quantity:
            raise ValidationError(
                "The stock is no longer available for a complete receipt reversal."
            )
        StockMovement.objects.create(
            company=company,
            receipt_line=movement.receipt_line,
            warehouse_id=movement.warehouse_id,
            item_id=movement.item_id,
            unit_id=movement.unit_id,
            quantity=-movement.quantity,
            kind="reversal",
            actor=actor,
        )
    check_source_reversal(company, receipt=row)
    post_stock(actor, company, row, receipt=True, reversal=True)
    row.reversed_by, row.reversed_at, row.reversal_reason = actor, timezone.now(), note.strip()
    row.version += 1
    row.save()
    row.order.version += 1
    row.order.save(update_fields=["version"])
    audit(
        company,
        actor,
        "purchasing.receipt_reversed",
        row,
        note=note.strip(),
        order_version=row.order.version,
    )
    return row
