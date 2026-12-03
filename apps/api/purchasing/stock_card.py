"""Item stock card: every movement of one item in one warehouse between two dates.

Movements are dated by the company-local calendar day of their `occurred_at` timestamp, the only
date a stock movement carries (stock commands never accept a backdated date). The closing quantity
at `to` therefore equals the quantity the stock balances report shows for the same warehouse and
item once nothing later has moved. Costs come from the immutable per-movement valuation records:
running value is each movement's own `value_after`, and the opening and closing values use the
same "latest cost record through a business date" rule as the stock valuation report. Costs need
`finance.read`, like the valuation endpoints; without it the card is quantity-only.
"""

from contextlib import contextmanager
from datetime import datetime, time, timedelta
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from django.db import connection, transaction
from django.db.models import DecimalField, Sum
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from masters.api import ERRORS
from masters.models import Item

from .models import StockDocument, StockMovement, Warehouse

MAX_CARD_LINES = 5000
QUANTITY = DecimalField(max_digits=38, decimal_places=6)
REVERSAL_KINDS = {"reversal", "undo_in", "undo_out"}
SOURCE_LABELS = {
    "receipt": "Goods receipt",
    "issue": "Stock issue",
    "transfer": "Warehouse transfer",
    "supplier_return": "Supplier return",
    "customer_return": "Customer return",
    "sales_dispatch": "Sales dispatch",
    "opening": "Opening stock",
    "count": "Stock count adjustment",
    "reversal": "Reversal",
}


def check_range(self, attrs):
    if attrs["from"] > attrs["to"]:
        raise serializers.ValidationError({"from": "The start date cannot be after the end date."})
    return attrs


CardQuery = type(
    "CardQuery",
    (StrictInput, serializers.Serializer),
    {
        "warehouse_id": serializers.UUIDField(),
        "item_id": serializers.UUIDField(),
        "from": serializers.DateField(),
        "to": serializers.DateField(),
        "validate": check_range,
    },
)


def query_parameters():
    return [
        OpenApiParameter("warehouse_id", OpenApiTypes.UUID, required=True),
        OpenApiParameter("item_id", OpenApiTypes.UUID, required=True),
        OpenApiParameter("from", OpenApiTypes.DATE, required=True),
        OpenApiParameter("to", OpenApiTypes.DATE, required=True),
    ]


class CardWarehouse(serializers.Serializer):
    id = serializers.UUIDField()
    code = serializers.CharField()
    name = serializers.CharField()


class CardItem(serializers.Serializer):
    id = serializers.UUIDField()
    code = serializers.CharField()
    name = serializers.CharField()
    unit_code = serializers.CharField()
    unit_decimal_places = serializers.IntegerField()


def amount(**extra):
    return serializers.DecimalField(max_digits=38, decimal_places=4, **extra)


def quantity(**extra):
    return serializers.DecimalField(max_digits=38, decimal_places=6, **extra)


class CardLine(serializers.Serializer):
    movement_id = serializers.UUIDField()
    occurred_at = serializers.DateTimeField()
    date = serializers.DateField()
    kind = serializers.CharField()
    source = serializers.ChoiceField(choices=list(SOURCE_LABELS))
    document_kind = serializers.CharField()
    number = serializers.CharField()
    reference = serializers.CharField()
    receipt_id = serializers.UUIDField(allow_null=True)
    stock_document_id = serializers.UUIDField(allow_null=True)
    quantity_in = quantity()
    quantity_out = quantity()
    running_quantity = quantity()
    value_in = amount(allow_null=True)
    value_out = amount(allow_null=True)
    running_value = amount(allow_null=True)
    reverses_id = serializers.UUIDField(allow_null=True)
    reversal_id = serializers.UUIDField(allow_null=True)


StockCardRead = type(
    "StockCardRead",
    (serializers.Serializer,),
    {
        "warehouse": CardWarehouse(),
        "item": CardItem(),
        "from": serializers.DateField(),
        "to": serializers.DateField(),
        "valuation_active": serializers.BooleanField(),
        "currency": serializers.CharField(allow_null=True),
        "decimal_places": serializers.IntegerField(allow_null=True),
        "opening_quantity": quantity(),
        "opening_value": amount(allow_null=True),
        "lines": CardLine(many=True),
        "total_in": quantity(),
        "total_out": quantity(),
        "closing_quantity": quantity(),
        "closing_value": amount(allow_null=True),
    },
)


@contextmanager
def stock_report_scope(user, company_id):
    """Keep quantities and costs consistent with concurrent stock commands."""
    with transaction.atomic():
        require_permission(user, company_id, "inventory.read")
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM foundation_company WHERE id=%s FOR SHARE", [str(company_id)]
                )
        member = require_permission(user, company_id, "inventory.read")
        require_permission(user, company_id, "catalog.read")
        yield member


def sees_costs(user, company_id):
    try:
        require_permission(user, company_id, "finance.read")
    except PermissionDenied:
        return False
    return True


def day_bounds(company, day_from, day_to):
    zone = ZoneInfo(company.timezone)
    start = datetime.combine(day_from, time.min, zone)
    try:
        end = datetime.combine(day_to + timedelta(days=1), time.min, zone)
    except OverflowError:
        end = None
    return start, end


def value_through(company_id, warehouse_id, item_id, day, cutover):
    """Latest finalized cost record through `day`; None before a historical cutover."""
    from accounting.models import StockValue

    if day is None or (cutover and day < cutover):
        return None
    row = (
        StockValue.objects.filter(
            company_id=company_id,
            warehouse_id=warehouse_id,
            item_id=item_id,
            posting__finalized=True,
            posting__posting_date__lte=day,
        )
        .order_by("-id")
        .first()
    )
    return row.value_after if row else Decimal(0)


def link_maps(company_id, rows):
    """Original and reversal movement ids of each source line, wherever they fall in time."""
    receipt_lines = {row.receipt_line_id for row in rows if row.receipt_line_id}
    document_lines = {row.document_line_id for row in rows if row.document_line_id}
    originals, reversals = {}, {}
    if not receipt_lines and not document_lines:
        return originals, reversals
    from django.db.models import Q

    related = StockMovement.objects.filter(company_id=company_id).filter(
        Q(receipt_line_id__in=receipt_lines) | Q(document_line_id__in=document_lines)
    )
    for pk, receipt_line_id, document_line_id, kind in related.values_list(
        "id", "receipt_line_id", "document_line_id", "kind"
    ):
        key = receipt_line_id or document_line_id
        (reversals if kind in REVERSAL_KINDS else originals)[key] = pk
    return originals, reversals


def describe(row, dispatches):
    if row.receipt_line_id:
        receipt = row.receipt_line.receipt
        base, number, reference = "receipt", receipt.number, receipt.order.number
        receipt_id, document_id = receipt.pk, None
    else:
        document = row.document_line.document
        base = document.kind
        if base == StockDocument.Kind.ISSUE and document.pk in dispatches:
            base = "sales_dispatch"
        number, reference = document.number, document.reference
        receipt_id, document_id = None, document.pk
    return base, number, reference, receipt_id, document_id


@contextmanager
def stock_card_report(user, company_id, raw):
    """Shared by the JSON report and its CSV export so the two cannot drift."""
    from accounting.models import StockValuationSetup
    from accounting.valuation_api import cutover_date
    from sales.models import SalesFulfillment

    with stock_report_scope(user, company_id) as member:
        query = CardQuery(data=raw)
        query.is_valid(raise_exception=True)
        values = query.validated_data
        day_from, day_to = values["from"], values["to"]
        warehouse = get_object_or_404(
            Warehouse.objects, pk=values["warehouse_id"], company_id=company_id
        )
        item = get_object_or_404(
            Item.objects.select_related("base_unit"), pk=values["item_id"], company_id=company_id
        )
        setup = None
        if sees_costs(user, company_id):
            setup = (
                StockValuationSetup.objects.filter(company_id=company_id)
                .select_related("ledger")
                .first()
            )
        cutover = cutover_date(setup) if setup else None
        start, end = day_bounds(member.company, day_from, day_to)
        bucket = StockMovement.objects.filter(
            company_id=company_id, warehouse_id=warehouse.pk, item_id=item.pk
        )
        opening = bucket.filter(occurred_at__lt=start).aggregate(
            total=Sum("quantity", default=0, output_field=QUANTITY)
        )["total"]
        window = bucket.filter(occurred_at__gte=start)
        if end is not None:
            window = window.filter(occurred_at__lt=end)
        rows = list(
            window.select_related(
                "valuation",
                "receipt_line__receipt__order",
                "document_line__document",
            ).order_by("occurred_at", "id")[: MAX_CARD_LINES + 1]
        )
        if len(rows) > MAX_CARD_LINES:
            raise serializers.ValidationError(
                f"This stock card has more than {MAX_CARD_LINES:,} lines in this range. "
                "Narrow the dates."
            )
        originals, reversals = link_maps(company_id, rows)
        dispatches = set(
            SalesFulfillment.objects.filter(
                company_id=company_id,
                stock_document_id__in={
                    row.document_line.document_id for row in rows if row.document_line_id
                },
            ).values_list("stock_document_id", flat=True)
        )
        zone = ZoneInfo(member.company.timezone)
        with localcontext() as context:
            context.prec = 48
            running = Decimal(opening)
            total_in = total_out = Decimal(0)
            lines = []
            for row in rows:
                running += row.quantity
                base, number, reference, receipt_id, document_id = describe(row, dispatches)
                reversal = row.kind in REVERSAL_KINDS
                key = row.receipt_line_id or row.document_line_id
                valuation = getattr(row, "valuation", None) if setup else None
                delta = valuation.value_delta if valuation else None
                total_in += max(row.quantity, Decimal(0))
                total_out += max(-row.quantity, Decimal(0))
                lines.append(
                    {
                        "movement_id": row.pk,
                        "occurred_at": row.occurred_at,
                        "date": row.occurred_at.astimezone(zone).date(),
                        "kind": row.kind,
                        "source": "reversal" if reversal else base,
                        "document_kind": SOURCE_LABELS[base],
                        "number": number,
                        "reference": reference,
                        "receipt_id": receipt_id,
                        "stock_document_id": document_id,
                        "quantity_in": max(row.quantity, Decimal(0)),
                        "quantity_out": max(-row.quantity, Decimal(0)),
                        "running_quantity": running,
                        "value_in": None if delta is None else max(delta, Decimal(0)),
                        "value_out": None if delta is None else max(-delta, Decimal(0)),
                        "running_value": valuation.value_after if valuation else None,
                        "reverses_id": originals.get(key) if reversal else None,
                        "reversal_id": None if reversal else reversals.get(key),
                    }
                )
        before = day_from - timedelta(days=1) if day_from > day_from.min else None
        args = (company_id, warehouse.pk, item.pk)
        yield (
            member,
            warehouse,
            item,
            {
                "warehouse": warehouse,
                "item": {
                    "id": item.pk,
                    "code": item.code,
                    "name": item.name,
                    "unit_code": item.base_unit.code,
                    "unit_decimal_places": item.base_unit.decimal_places,
                },
                "from": day_from,
                "to": day_to,
                "valuation_active": setup is not None,
                "currency": setup.ledger.currency if setup else None,
                "decimal_places": setup.ledger.decimal_places if setup else None,
                "opening_quantity": opening,
                "opening_value": value_through(*args, before, cutover) if setup else None,
                "lines": lines,
                "total_in": total_in,
                "total_out": total_out,
                "closing_quantity": running,
                "closing_value": value_through(*args, day_to, cutover) if setup else None,
            },
        )


class StockCard(TenantAPIView):
    @extend_schema(
        operation_id="stock_card",
        parameters=query_parameters(),
        responses={200: StockCardRead, **ERRORS},
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        with stock_card_report(request.user, company_id, raw) as (_, _, _, data):
            return Response(StockCardRead(data).data)
