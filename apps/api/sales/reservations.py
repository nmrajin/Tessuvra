"""Reserve stock on an order line and keep fulfillment consumption traceable."""

from collections import defaultdict
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone

from foundation.access import require_permission
from foundation.services import audit
from purchasing.fulfillment import decimal_value, enabled, fingerprint
from purchasing.services import lock_company

from .models import SalesOrder, SalesReservation


def reservation_quantities(rows):
    return rows.annotate(
        consumed=Coalesce(
            Sum(
                "dispatches__reserved_quantity", filter=Q(dispatches__fulfillment__status="posted")
            ),
            Decimal(0),
        ),
        held=F("quantity") - F("consumed"),
    )


def stock_reservations(company_id, warehouse_id, item_id):
    rows = SalesReservation.objects.filter(
        company_id=company_id,
        warehouse_id=warehouse_id,
        order_line__item_id=item_id,
        released_at__isnull=True,
    )
    return sum(reservation_quantities(rows).values_list("held", flat=True), Decimal(0))


def for_delivery(selected, quantities, fulfilled, warehouse_id):
    from .services import SalesConflict

    rows = SalesReservation.objects.filter(order_line__in=selected, released_at__isnull=True)
    committed, matched, usage = defaultdict(Decimal), {}, {}
    for row in reservation_quantities(rows):
        committed[row.order_line_id] += row.held
        if str(row.warehouse_id) == warehouse_id and row.held:
            matched[row.order_line_id] = row
    for line in selected:
        row = matched.get(line.pk)
        quantity = quantities[str(line.pk)]
        used = min(row.held, quantity) if row else Decimal(0)
        if (
            fulfilled.get(line.pk, Decimal(0)) + committed[line.pk] + quantity - used
            > line.quantity
        ):
            raise SalesConflict(
                "Release the reservation or fulfill those units from its warehouse."
            )
        if row:
            usage[line.pk] = (row.pk, used)
    return usage


@transaction.atomic
def reserve(actor, company_id, order_id, order_line_id, warehouse_id, quantity, client_token):
    from purchasing.inventory import verify_available
    from purchasing.models import Warehouse

    from .services import SalesConflict, fulfilled_quantities

    company = lock_company(actor, company_id, "sales.reserve")
    for permission in ("sales.read", "inventory.read"):
        require_permission(actor, company_id, permission)
    quantity = decimal_value(quantity, 6, Decimal("1e12"))
    digest = fingerprint(
        actor,
        {
            "order": str(order_id),
            "line": str(order_line_id),
            "warehouse": str(warehouse_id),
            "quantity": format(quantity, ".6f"),
        },
    )
    rows = SalesReservation.objects.filter(company=company)
    prior = rows.filter(client_token=client_token).first()
    if prior:
        if prior.creation_hash != digest:
            raise SalesConflict(
                "This submission was already used for different reservation details."
            )
        return prior, False
    enabled(company, "sales")
    enabled(company, "inventory")
    order = get_object_or_404(SalesOrder.objects, company=company, pk=order_id)
    if order.status != SalesOrder.Status.CONFIRMED:
        raise SalesConflict("Reserve stock on a confirmed sales order.")
    line = get_object_or_404(order.lines.select_related("item", "unit"), pk=order_line_id)
    if line.snapshot["kind"] != "stock" or not line.item.is_active or not line.unit.is_active:
        raise ValidationError("Choose an available stock item and unit from this order.")
    if quantity != quantity.quantize(Decimal(1).scaleb(-line.unit.decimal_places)):
        raise ValidationError(f"Check the quantity precision for {line.snapshot['item_code']}.")
    warehouse = get_object_or_404(
        Warehouse.objects, company=company, pk=warehouse_id, is_active=True
    )
    open_rows = rows.filter(order_line=line, released_at__isnull=True)
    if open_rows.filter(warehouse=warehouse).exists():
        raise SalesConflict(
            "Release the existing reservation before changing it at this warehouse."
        )
    held = sum(reservation_quantities(open_rows).values_list("held", flat=True), Decimal(0))
    fulfilled = fulfilled_quantities(order).get(line.pk, Decimal(0))
    if fulfilled + held + quantity > line.quantity:
        raise SalesConflict("Reservation exceeds the remaining unreserved order quantity.")
    verify_available(company_id, {(warehouse.pk, line.item_id): quantity})
    row = rows.create(
        company=company,
        order_line=line,
        warehouse=warehouse,
        quantity=quantity,
        client_token=client_token,
        creation_hash=digest,
        created_by=actor,
    )
    audit(company, actor, "sales.stock_reserved", row, order=order.number, quantity=str(quantity))
    return row, True


def release_record(actor, company, row, reason):
    row.released_by = actor
    row.released_at = timezone.now()
    row.release_reason = reason
    row.save(update_fields=["released_at", "released_by", "release_reason"])
    audit(company, actor, "sales.reservation_released", row, reason=reason)


@transaction.atomic
def release(actor, company_id, order_id, record_id, reason):
    from .services import SalesConflict

    company = lock_company(actor, company_id, "sales.reserve")
    for permission in ("sales.read", "inventory.read"):
        require_permission(actor, company_id, permission)
    row = get_object_or_404(
        SalesReservation.objects, company=company, order_line__order_id=order_id, pk=record_id
    )
    reason = reason.strip()
    if not reason or len(reason) > 1000:
        raise ValidationError("Give a release reason up to 1000 characters.")
    if row.released_at:
        if row.released_by_id == actor.pk and row.release_reason == reason:
            return row
        raise SalesConflict("This reservation has already been released.")
    release_record(actor, company, row, reason)
    return row


def release_order(actor, company, order, reason):
    for row in SalesReservation.objects.filter(order_line__order=order, released_at__isnull=True):
        release_record(actor, company, row, reason)
