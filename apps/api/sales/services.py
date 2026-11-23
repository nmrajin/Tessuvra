from decimal import ROUND_HALF_UP, Decimal, localcontext
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException

from foundation.access import require_permission
from foundation.services import audit
from masters.models import Item, Partner
from purchasing.fulfillment import decimal_value, enabled, fingerprint, number
from purchasing.inventory import identifier, post_document, reverse_document
from purchasing.models import Warehouse
from purchasing.services import lock_company

from .models import SalesFulfillment, SalesFulfillmentLine, SalesOrder, SalesOrderLine
from .reservations import for_delivery, release_order


class SalesConflict(APIException):
    status_code = 409
    default_code = "sales_order_conflict"


@transaction.atomic
def confirm(actor, company_id, customer_id, client_token, lines, reference="", note=""):
    company = lock_company(actor, company_id, "sales.order")
    for permission in ("sales.read", "catalog.read", "partners.read"):
        require_permission(actor, company_id, permission)
    reference, note = reference.strip().upper(), note.strip()
    if len(reference) > 100 or len(note) > 1000:
        raise ValidationError("Check the length of the customer reference and order note.")
    if not isinstance(lines, list) or not 1 <= len(lines) <= 50:
        raise ValidationError("Supply between one and fifty sales lines.")
    normalized = []
    item_ids = set()
    for line in lines:
        if not isinstance(line, dict) or set(line) != {"item_id", "quantity", "unit_price"}:
            raise ValidationError("Only item, quantity and unit price are allowed on a sales line.")
        try:
            item_id = UUID(str(line["item_id"]))
        except (TypeError, ValueError):
            raise ValidationError("Select a valid sales item.") from None
        if item_id in item_ids:
            raise ValidationError("Each item can appear only once in a sales order.")
        item_ids.add(item_id)
        quantity = decimal_value(line["quantity"], 6, Decimal("1e12"))
        unit_price = decimal_value(line["unit_price"], 4, Decimal("1e12"), positive=False)
        normalized.append((item_id, quantity, unit_price))
    canonical = [
        (str(item), format(qty, ".6f"), format(price, ".4f")) for item, qty, price in normalized
    ]
    creation_hash = fingerprint(
        actor,
        {"customer": str(customer_id), "lines": canonical, "reference": reference, "note": note},
    )
    orders = SalesOrder.objects.filter(company=company)
    existing = (
        orders.filter(client_token=client_token).exclude(status=SalesOrder.Status.BUILDING).first()
    )
    if existing:
        if existing.creation_hash != creation_hash:
            raise SalesConflict(
                "This submission was already used with different sales order details."
            )
        return existing, False
    enabled(company, "sales")
    customer = get_object_or_404(
        Partner.objects, company=company, pk=customer_id, is_active=True, is_customer=True
    )
    if (
        reference
        and orders.filter(
            customer=customer, reference=reference, status=SalesOrder.Status.CONFIRMED
        ).exists()
    ):
        raise SalesConflict("An active order already uses this customer reference.")
    items = (
        Item.objects.filter(
            company=company, pk__in=item_ids, is_active=True, base_unit__is_active=True
        )
        .select_related("base_unit")
        .in_bulk()
    )
    if len(items) != len(item_ids):
        raise ValidationError("Select available items and units from this company.")
    records = []
    with localcontext() as context:
        context.prec = 48
        for item_id, quantity, unit_price in normalized:
            item = items[item_id]
            unit = item.base_unit
            if quantity != quantity.quantize(Decimal(1).scaleb(-unit.decimal_places)):
                raise ValidationError(f"Check the quantity precision for {item.code}.")
            records.append(
                SalesOrderLine(
                    company=company,
                    item=item,
                    unit=unit,
                    position=len(records) + 1,
                    quantity=quantity,
                    unit_price=unit_price,
                    amount=(quantity * unit_price).quantize(
                        Decimal(".0001"), rounding=ROUND_HALF_UP
                    ),
                    snapshot={
                        "item_code": item.code,
                        "item_name": item.name,
                        "unit_code": unit.code,
                        "kind": item.kind,
                    },
                )
            )
        total = sum((record.amount for record in records), Decimal(0))
    order = SalesOrder.objects.create(
        company=company,
        customer=customer,
        number=number(company, "SO"),
        currency=company.currency,
        customer_snapshot={
            "code": customer.code,
            "name": customer.name,
            "address": customer.address,
        },
        reference=reference,
        note=note,
        total=total,
        client_token=client_token,
        creation_hash=creation_hash,
        created_by=actor,
    )
    for record in records:
        record.order = order
    SalesOrderLine.objects.bulk_create(records)
    order.status = SalesOrder.Status.CONFIRMED
    order.save(update_fields=["status"])
    audit(
        company,
        actor,
        "sales.order_confirmed",
        order,
        number=order.number,
        total=str(total),
        currency=order.currency,
    )
    return order, True


@transaction.atomic
def cancel(actor, company_id, record_id, version, reason):
    company = lock_company(actor, company_id, "sales.cancel")
    require_permission(actor, company_id, "sales.read")
    order = get_object_or_404(
        SalesOrder.objects.exclude(status=SalesOrder.Status.BUILDING), company=company, pk=record_id
    )
    reason = reason.strip()
    if not reason or len(reason) > 1000:
        raise ValidationError("Provide a cancellation reason up to 1000 characters.")
    if (
        order.status == SalesOrder.Status.CANCELLED
        and order.version == version + 1
        and (order.cancelled_by_id == actor.pk and order.cancellation_reason == reason)
    ):
        return order
    if order.version != version or order.status != SalesOrder.Status.CONFIRMED:
        raise SalesConflict("This sales order changed. Reload its current state before cancelling.")
    if order.fulfillments.filter(status=SalesFulfillment.Status.POSTED).exists():
        raise SalesConflict("Reverse active fulfillment before cancelling the sales order.")
    release_order(actor, company, order, reason)
    order.status = SalesOrder.Status.CANCELLED
    order.version += 1
    order.cancelled_by = actor
    order.cancelled_at = timezone.now()
    order.cancellation_reason = reason
    order.save(
        update_fields=["status", "version", "cancelled_at", "cancelled_by", "cancellation_reason"]
    )
    audit(company, actor, "sales.order_cancelled", order, number=order.number, reason=reason)
    return order


def fulfilled_quantities(order):
    return dict(
        SalesFulfillmentLine.objects.filter(
            fulfillment__order=order, fulfillment__status=SalesFulfillment.Status.POSTED
        )
        .values("order_line_id")
        .annotate(total=Sum("quantity"))
        .order_by()
        .values_list("order_line_id", "total")
    )


@transaction.atomic
def fulfill(actor, company_id, record_id, version, client_token, lines, warehouse_id=None, note=""):
    company = lock_company(actor, company_id, "sales.fulfill")
    require_permission(actor, company_id, "sales.read")
    order = get_object_or_404(
        SalesOrder.objects.exclude(status=SalesOrder.Status.BUILDING), company=company, pk=record_id
    )
    warehouse_id = identifier(warehouse_id)
    note = note.strip()
    if len(note) > 1000:
        raise ValidationError("Use a fulfillment note of up to 1000 characters.")
    if not isinstance(lines, list) or not 1 <= len(lines) <= 50:
        raise ValidationError("Supply between one and fifty order lines.")
    quantities = {}
    for line in lines:
        if not isinstance(line, dict) or set(line) != {"order_line_id", "quantity"}:
            raise ValidationError("Supply the order line and quantity for each delivery line.")
        line_id = identifier(line["order_line_id"])
        if not line_id or line_id in quantities:
            raise ValidationError("Select distinct sales order lines.")
        quantities[line_id] = decimal_value(line["quantity"], 6, Decimal("1e12"))
    digest = fingerprint(
        actor,
        {
            "order": str(order.pk),
            "warehouse": warehouse_id,
            "note": note,
            "lines": {key: format(qty, ".6f") for key, qty in quantities.items()},
        },
    )
    existing = SalesFulfillment.objects.filter(company=company, client_token=client_token).first()
    if existing:
        if existing.creation_hash != digest:
            raise SalesConflict(
                "This submission was already used with different fulfillment details."
            )
        return existing, False
    if order.status != SalesOrder.Status.CONFIRMED or order.version != version:
        raise SalesConflict("Reload the confirmed sales order before posting fulfillment.")
    enabled(company, "sales")
    selected = list(order.lines.filter(pk__in=quantities).select_related("item", "unit"))
    if len(selected) != len(quantities):
        raise ValidationError("Select lines from this sales order.")
    totals = fulfilled_quantities(order)
    stock_lines = []
    for line in selected:
        quantity = quantities[str(line.pk)]
        if quantity != quantity.quantize(Decimal(1).scaleb(-line.unit.decimal_places)):
            raise ValidationError(f"Check the quantity precision for {line.snapshot['item_code']}.")
        if quantity + totals.get(line.pk, Decimal(0)) > line.quantity:
            raise SalesConflict("Fulfillment exceeds the remaining order quantity.")
        if line.item.kind == "stock":
            stock_lines.append({"item_id": line.item_id, "quantity": quantity})
    if bool(warehouse_id) != bool(stock_lines):
        raise ValidationError("Select a warehouse for stock items and leave it empty for services.")
    reserved = for_delivery(selected, quantities, totals, warehouse_id)
    delivery_number = number(company, "SD")
    warehouse = document = None
    if stock_lines:
        warehouse = get_object_or_404(Warehouse.objects, company=company, pk=warehouse_id)
        document, _ = post_document(
            actor,
            company.pk,
            "issue",
            uuid4(),
            stock_lines,
            "Customer fulfillment",
            source_warehouse_id=warehouse.pk,
            reference=f"{order.number} / {delivery_number}",
            reservation_usage={
                (warehouse.pk, line.item_id): reserved[line.pk][1]
                for line in selected
                if line.pk in reserved
            },
        )
    row = SalesFulfillment.objects.create(
        company=company,
        order=order,
        warehouse=warehouse,
        stock_document=document,
        number=delivery_number,
        note=note,
        client_token=client_token,
        creation_hash=digest,
        created_by=actor,
    )
    delivered = []
    for line in selected:
        reservation_id, used = reserved.get(line.pk, (None, Decimal(0)))
        delivered.append(
            SalesFulfillmentLine(
                company=company,
                fulfillment=row,
                order_line=line,
                quantity=quantities[str(line.pk)],
                reservation_id=reservation_id,
                reserved_quantity=used,
            )
        )
    SalesFulfillmentLine.objects.bulk_create(delivered)
    row.status = SalesFulfillment.Status.POSTED
    row.save(update_fields=["status"])
    audit(company, actor, "sales.fulfillment_posted", row, number=row.number, order=order.number)
    return row, True


@transaction.atomic
def reverse_fulfillment(actor, company_id, record_id, fulfillment_id, reason):
    from accounting.receivables import check_fulfillment_reversal

    company = lock_company(actor, company_id, "sales.reverse")
    require_permission(actor, company_id, "sales.read")
    row = get_object_or_404(
        SalesFulfillment.objects.exclude(status=SalesFulfillment.Status.BUILDING).select_related(
            "stock_document", "order"
        ),
        company=company,
        order_id=record_id,
        pk=fulfillment_id,
    )
    reason = reason.strip()
    if not reason or len(reason) > 1000:
        raise ValidationError("Provide a reversal reason up to 1000 characters.")
    if row.status == SalesFulfillment.Status.REVERSED:
        if row.reversed_by_id == actor.pk and row.reversal_reason == reason:
            return row
        raise SalesConflict("This fulfillment has already been reversed.")
    check_fulfillment_reversal(company, row)
    row.status = SalesFulfillment.Status.REVERSED
    row.reversed_at = timezone.now()
    row.reversed_by = actor
    row.reversal_reason = reason
    row.save(update_fields=["status", "reversed_at", "reversed_by", "reversal_reason"])
    if row.stock_document_id:
        reverse_document(
            actor, company.pk, row.stock_document_id, row.stock_document.version, reason
        )
    audit(
        company,
        actor,
        "sales.fulfillment_reversed",
        row,
        number=row.number,
        order=row.order.number,
        reason=reason,
    )
    return row
