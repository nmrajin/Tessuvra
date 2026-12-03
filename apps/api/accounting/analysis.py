"""Sales and purchase analysis: period totals per partner or per item, read-only.

Both reports sum the posted customer (or supplier) documents dated inside [from, to] by their
posting date: invoiced (or billed) amounts, credits (return credit notes and service credits)
and the net of the two. A reversal posts its own entry and subtracts its source in the period it
is dated, so a reversal outside the range leaves the source counted. Opening documents are
balances, not activity, and are excluded together with their reversals. Both groupings are built
from the same per-document item split, so their totals are always equal.

Item grouping divides each document amount across its source lines with exact apportionment at
ledger precision (the parts always add to the document amount): invoices by their frozen line
amounts, supplier bills by their matched line cost or by quantity times order price for a whole
receipt, and return credit notes by returned quantity times price. Documents without items
(unmatched supplier bills and service credits) go to one "(no item)" row.
"""

from contextlib import contextmanager
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, localcontext

from django.db.models import F
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from foundation.api import StrictInput, TenantAPIView
from masters.api import ERRORS
from masters.models import Item, Partner
from purchasing.models import ReceiptLine, StockDocumentLine
from sales.models import SalesFulfillmentLine

from .api import validate
from .models import PayableEntry, PayableMatch, PayableSetup, ReceivableEntry, ReceivableSetup
from .payables_api import authorize as authorize_payables
from .receivables_api import authorize as authorize_receivables
from .services import ledger_for, report_scope

MAX_ANALYSIS_ROWS = 5000
NO_ITEM = "(no item)"
MONEY = {"max_digits": 38, "decimal_places": 4}
QUANTITY = {"max_digits": 38, "decimal_places": 6, "allow_null": True}


def check_range(self, attrs):
    if attrs["from"] > attrs["to"]:
        raise serializers.ValidationError({"from": "The start date cannot be after the end date."})
    return attrs


def query_serializer(name, groups):
    return type(
        name,
        (StrictInput, serializers.Serializer),
        {
            "from": serializers.DateField(),
            "to": serializers.DateField(),
            "group": serializers.ChoiceField(choices=groups),
            "validate": check_range,
        },
    )


SalesAnalysisQuery = query_serializer("SalesAnalysisQuery", ["customer", "item"])
PurchaseAnalysisQuery = query_serializer("PurchaseAnalysisQuery", ["supplier", "item"])


def query_parameters(groups):
    return [
        OpenApiParameter("from", OpenApiTypes.DATE, required=True),
        OpenApiParameter("to", OpenApiTypes.DATE, required=True),
        OpenApiParameter("group", OpenApiTypes.STR, required=True, enum=groups),
    ]


def read_serializer(name, measure):
    row = type(
        f"{name}Row",
        (serializers.Serializer,),
        {
            "id": serializers.UUIDField(allow_null=True),
            "code": serializers.CharField(),
            "name": serializers.CharField(),
            measure: serializers.DecimalField(**MONEY),
            "credits": serializers.DecimalField(**MONEY),
            "net": serializers.DecimalField(**MONEY),
            "quantity_" + measure: serializers.DecimalField(**QUANTITY),
            "quantity_credited": serializers.DecimalField(**QUANTITY),
            "average_net_price": serializers.DecimalField(
                max_digits=38, decimal_places=4, allow_null=True
            ),
        },
    )
    totals = type(
        f"{name}Totals",
        (serializers.Serializer,),
        {
            measure: serializers.DecimalField(**MONEY),
            "credits": serializers.DecimalField(**MONEY),
            "net": serializers.DecimalField(**MONEY),
            "quantity_" + measure: serializers.DecimalField(**QUANTITY),
            "quantity_credited": serializers.DecimalField(**QUANTITY),
        },
    )
    return type(
        name,
        (serializers.Serializer,),
        {
            "group": serializers.CharField(),
            "currency": serializers.CharField(),
            "decimal_places": serializers.IntegerField(),
            "from": serializers.DateField(),
            "to": serializers.DateField(),
            "results": row(many=True),
            "totals": totals(),
        },
    )


SalesAnalysisRead = read_serializer("SalesAnalysisRead", "invoiced")
PurchaseAnalysisRead = read_serializer("PurchaseAnalysisRead", "billed")


def apportion(total, weights, precision):
    """Split `total` into len(weights) parts at `precision` that add up to exactly `total`."""
    step = Decimal(1).scaleb(-precision)
    with localcontext() as context:
        context.prec = 50
        weights = list(weights)
        weight_sum = sum(weights, Decimal(0))
        if weight_sum <= 0:
            weights, weight_sum = [Decimal(1)] * len(weights), Decimal(len(weights))
        exact = [total * weight / weight_sum for weight in weights]
        parts = [value.quantize(step, rounding=ROUND_FLOOR) for value in exact]
        leftover = int(((total - sum(parts, Decimal(0))) / step).to_integral_value())
        by_remainder = sorted(range(len(parts)), key=lambda i: (parts[i] - exact[i], i))
        for index in by_remainder[:leftover]:
            parts[index] += step
    return parts


def split_entry(entry, parts, precision):
    """Signed contributions of one entry: (item_id, amount, quantity) per item part."""
    sign = -1 if entry["reverses_id"] else 1
    parts = parts or [(None, Decimal(1), Decimal(0))]
    amounts = apportion(entry["amount"], [weight for _, weight, _ in parts], precision)
    return [
        (item_id, sign * amount, sign * quantity)
        for (item_id, _, quantity), amount in zip(parts, amounts, strict=True)
    ]


def summarize(entries, parts_for, party_of, *, increase, group, precision):
    """Group signed contributions; a partner grouping carries no quantities."""
    totals = {}
    for entry in entries:
        for item_id, amount, quantity in split_entry(entry, parts_for(entry), precision):
            key = party_of(entry) if group != "item" else item_id
            row = totals.setdefault(key, [Decimal(0)] * 4)
            if entry["kind"] == increase:
                row[0] += amount
                row[2] += quantity
            else:
                row[1] += amount
                row[3] += quantity
    return totals


def build_rows(totals, labels, *, group, measure):
    rows = []
    with localcontext() as context:
        context.prec = 50
        for key, (billed, credits, quantity, returned) in totals.items():
            code, name = labels.get(key, (NO_ITEM, "") if group == "item" else ("", ""))
            net = billed - credits
            by_item = group == "item"
            remaining = quantity - returned
            rows.append(
                {
                    "id": key,
                    "code": code,
                    "name": name,
                    measure: billed,
                    "credits": credits,
                    "net": net,
                    f"quantity_{measure}": quantity if by_item else None,
                    "quantity_credited": returned if by_item else None,
                    "average_net_price": (
                        (net / remaining).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                        if by_item and remaining
                        else None
                    ),
                }
            )
    rows.sort(key=lambda row: (-row["net"], row["code"]))
    return rows


def grand_totals(rows, measure, group):
    def add(key):
        return sum((row[key] for row in rows), Decimal(0))

    by_item = group == "item"
    return {
        measure: add(measure),
        "credits": add("credits"),
        "net": add("net"),
        f"quantity_{measure}": add(f"quantity_{measure}") if by_item else None,
        "quantity_credited": add("quantity_credited") if by_item else None,
    }


def labels_for(totals, group):
    keys = [key for key in totals if key is not None]
    if group == "item":
        return {row.pk: (row.code, row.name) for row in Item.objects.filter(pk__in=keys).order_by()}
    return {row.pk: (row.code, row.name) for row in Partner.objects.filter(pk__in=keys).order_by()}


def finish(entries, parts_for, party_of, *, increase, group, precision, measure):
    totals = summarize(
        entries, parts_for, party_of, increase=increase, group=group, precision=precision
    )
    if len(totals) > MAX_ANALYSIS_ROWS:
        raise serializers.ValidationError(
            f"This analysis has more than {MAX_ANALYSIS_ROWS:,} rows. Narrow the dates."
        )
    rows = build_rows(totals, labels_for(totals, group), group=group, measure=measure)
    return rows, grand_totals(rows, measure, group)


def by_document(rows, key, order):
    grouped = {}
    for row in rows.order_by(key, *order):
        grouped.setdefault(row[key], []).append(row)
    return grouped


def sales_parts(entries):
    """Item parts of customer invoices and return credit notes: (item, weight, quantity)."""
    fulfillments = {
        entry["fulfillment_id"] for entry in entries if entry["kind"] != "service_credit"
    }
    lines = by_document(
        SalesFulfillmentLine.objects.filter(fulfillment_id__in=fulfillments).values(
            "fulfillment_id",
            "quantity",
            item_id=F("order_line__item_id"),
            price=F("order_line__unit_price"),
        ),
        "fulfillment_id",
        ("order_line__position", "id"),
    )
    prices = {
        (fulfillment, row["item_id"]): row["price"]
        for fulfillment, rows in lines.items()
        for row in rows
    }
    returns = by_document(
        StockDocumentLine.objects.filter(
            document_id__in={e["stock_return_id"] for e in entries if e["stock_return_id"]}
        ).values("document_id", "item_id", "quantity"),
        "document_id",
        ("position",),
    )

    def parts_for(entry):
        if entry["kind"] == "invoice":
            return [
                (row["item_id"], row["quantity"] * row["price"], row["quantity"])
                for row in lines.get(entry["fulfillment_id"], [])
            ]
        if entry["kind"] == "credit":
            return [
                (
                    row["item_id"],
                    row["quantity"] * prices.get((entry["fulfillment_id"], row["item_id"]), 0),
                    row["quantity"],
                )
                for row in returns.get(entry["stock_return_id"], [])
            ]
        return []

    return parts_for


def purchase_parts(entries):
    """Item parts of supplier bills and return credit notes: (item, weight, quantity)."""
    matched = by_document(
        PayableMatch.objects.filter(
            bill_id__in={e["origin_id"] for e in entries if e["has_matches"]}
        ).values(
            "bill_id", "quantity", "accrual", "service_cost", item_id=F("receipt_line__item_id")
        ),
        "bill_id",
        ("id",),
    )
    receipt_lines = by_document(
        ReceiptLine.objects.filter(
            receipt_id__in={
                e["receipt_id"] for e in entries if e["kind"] == "bill" and not e["has_matches"]
            }
            - {None}
        ).values("receipt_id", "item_id", "quantity", price=F("order_line__unit_price")),
        "receipt_id",
        ("order_line__position", "id"),
    )
    returns = by_document(
        StockDocumentLine.objects.filter(
            document_id__in={e["stock_return_id"] for e in entries if e["stock_return_id"]}
        ).values(
            "document_id", "item_id", "quantity", price=F("receipt_line__order_line__unit_price")
        ),
        "document_id",
        ("position",),
    )

    def parts_for(entry):
        if entry["kind"] == "bill" and entry["has_matches"]:
            return [
                (row["item_id"], row["accrual"] + row["service_cost"], row["quantity"])
                for row in matched.get(entry["origin_id"], [])
            ]
        if entry["kind"] == "bill" and entry["receipt_id"]:
            return [
                (row["item_id"], row["quantity"] * row["price"], row["quantity"])
                for row in receipt_lines.get(entry["receipt_id"], [])
            ]
        if entry["kind"] == "credit":
            return [
                (row["item_id"], row["quantity"] * (row["price"] or 0), row["quantity"])
                for row in returns.get(entry["stock_return_id"], [])
            ]
        return []

    return parts_for


@contextmanager
def sales_analysis_report(user, company_id, raw):
    """Shared by the JSON report and its CSV export so the two cannot drift."""
    authorize_receivables(user, company_id)
    values = validate(SalesAnalysisQuery, raw)
    with report_scope(user, company_id) as member:
        get_object_or_404(ReceivableSetup.objects, company_id=company_id)
        ledger = ledger_for(member.company)
        rows = (
            ReceivableEntry.objects.filter(
                company_id=company_id,
                journal__status="posted",
                kind__in=["invoice", "credit", "service_credit"],
                opening__isnull=True,
                journal__entry_date__gte=values["from"],
                journal__entry_date__lte=values["to"],
            )
            .annotate(party=Coalesce("customer_id", "fulfillment__order__customer_id"))
            .values("kind", "amount", "reverses_id", "fulfillment_id", "stock_return_id", "party")
        )
        entries = list(rows.order_by("journal__entry_date", "created_at", "id"))
        rows, totals = finish(
            entries,
            sales_parts(entries),
            lambda entry: entry["party"],
            increase="invoice",
            group=values["group"],
            precision=ledger.decimal_places,
            measure="invoiced",
        )
        yield (
            member,
            {
                "group": values["group"],
                "currency": ledger.currency,
                "decimal_places": ledger.decimal_places,
                "from": values["from"],
                "to": values["to"],
                "results": rows,
                "totals": totals,
            },
        )


@contextmanager
def purchase_analysis_report(user, company_id, raw):
    """Shared by the JSON report and its CSV export so the two cannot drift."""
    authorize_payables(user, company_id)
    values = validate(PurchaseAnalysisQuery, raw)
    with report_scope(user, company_id) as member:
        get_object_or_404(PayableSetup.objects, company_id=company_id)
        ledger = ledger_for(member.company)
        rows = (
            PayableEntry.objects.filter(
                company_id=company_id,
                journal__status="posted",
                kind__in=["bill", "credit", "service_credit"],
                opening__isnull=True,
                journal__entry_date__gte=values["from"],
                journal__entry_date__lte=values["to"],
            )
            .annotate(origin_id=Coalesce("reverses_id", "id"), party=F("supplier_id"))
            .values(
                "kind",
                "amount",
                "reverses_id",
                "origin_id",
                "receipt_id",
                "has_matches",
                "stock_return_id",
                "party",
            )
        )
        entries = list(rows.order_by("journal__entry_date", "created_at", "id"))
        rows, totals = finish(
            entries,
            purchase_parts(entries),
            lambda entry: entry["party"],
            increase="bill",
            group=values["group"],
            precision=ledger.decimal_places,
            measure="billed",
        )
        yield (
            member,
            {
                "group": values["group"],
                "currency": ledger.currency,
                "decimal_places": ledger.decimal_places,
                "from": values["from"],
                "to": values["to"],
                "results": rows,
                "totals": totals,
            },
        )


class SalesAnalysis(TenantAPIView):
    @extend_schema(
        operation_id="receivables_analysis",
        parameters=query_parameters(["customer", "item"]),
        responses={200: SalesAnalysisRead, **ERRORS},
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        with sales_analysis_report(request.user, company_id, raw) as (_, data):
            return Response(SalesAnalysisRead(data).data)


class PurchaseAnalysis(TenantAPIView):
    @extend_schema(
        operation_id="payables_analysis",
        parameters=query_parameters(["supplier", "item"]),
        responses={200: PurchaseAnalysisRead, **ERRORS},
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        with purchase_analysis_report(request.user, company_id, raw) as (_, data):
            return Response(PurchaseAnalysisRead(data).data)
