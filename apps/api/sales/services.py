from decimal import ROUND_HALF_UP, Decimal, localcontext
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException

from foundation.access import require_permission
from foundation.services import audit
from masters.models import Item, Partner
from purchasing.fulfillment import decimal_value, enabled, fingerprint, number
from purchasing.services import lock_company

from .models import SalesOrder, SalesOrderLine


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
