"""Customer and supplier account statements: dated, read-only movement reports per partner.

Both statements list every posted entry that changes the partner balance, in posting order, with
a running balance. The closing balance equals the partner's net in the dated aging report for the
same date. Credit applications move credit between two documents of one partner and net to zero,
so both of their legs (and their reversals) are omitted.
"""

from contextlib import contextmanager
from decimal import Decimal, localcontext

from django.db.models import Case, DecimalField, F, Q, Sum, When
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from foundation.api import StrictInput, TenantAPIView
from masters.api import ERRORS
from masters.models import Partner

from .api import validate
from .models import PayableEntry, PayableSetup, ReceivableEntry, ReceivableSetup
from .payables_api import authorize as authorize_payables
from .receivables_api import authorize as authorize_receivables
from .services import ledger_for, report_scope

MAX_STATEMENT_LINES = 5000
TOTAL = DecimalField(max_digits=38, decimal_places=4)


def check_range(self, attrs):
    if attrs["from"] > attrs["to"]:
        raise serializers.ValidationError({"from": "The start date cannot be after the end date."})
    return attrs


def query_serializer(name, partner_field):
    """Query inputs; `from` is a Python keyword, so the class is built from a field map."""
    return type(
        name,
        (StrictInput, serializers.Serializer),
        {
            partner_field: serializers.UUIDField(),
            "from": serializers.DateField(),
            "to": serializers.DateField(),
            "validate": check_range,
        },
    )


CustomerStatementQuery = query_serializer("CustomerStatementQuery", "customer_id")
SupplierStatementQuery = query_serializer("SupplierStatementQuery", "supplier_id")


def query_parameters(partner_field):
    return [
        OpenApiParameter(partner_field, OpenApiTypes.UUID, required=True),
        OpenApiParameter("from", OpenApiTypes.DATE, required=True),
        OpenApiParameter("to", OpenApiTypes.DATE, required=True),
    ]


class StatementPartner(serializers.Serializer):
    id = serializers.UUIDField()
    code = serializers.CharField()
    name = serializers.CharField()


class StatementLine(serializers.Serializer):
    entry_id = serializers.UUIDField()
    date = serializers.DateField()
    kind = serializers.CharField()
    reference = serializers.CharField()
    applies_to = serializers.CharField()
    due_date = serializers.DateField(allow_null=True)
    increase = serializers.DecimalField(max_digits=38, decimal_places=4)
    decrease = serializers.DecimalField(max_digits=38, decimal_places=4)
    balance = serializers.DecimalField(max_digits=38, decimal_places=4)


def read_serializer(name):
    return type(
        name,
        (serializers.Serializer,),
        {
            "partner": StatementPartner(),
            "currency": serializers.CharField(),
            "decimal_places": serializers.IntegerField(),
            "from": serializers.DateField(),
            "to": serializers.DateField(),
            "opening_balance": serializers.DecimalField(max_digits=38, decimal_places=4),
            "lines": StatementLine(many=True),
            "closing_balance": serializers.DecimalField(max_digits=38, decimal_places=4),
        },
    )


CustomerStatementRead = read_serializer("CustomerStatementRead")
SupplierStatementRead = read_serializer("SupplierStatementRead")


def signed_effect(increases, decreases):
    """Balance effect of an entry: its reversal has the exact opposite sign; applications are 0."""
    reversal = Q(reverses__isnull=False)
    return Case(
        When(Q(kind__in=increases) & ~reversal, then=F("amount")),
        When(Q(kind__in=increases) & reversal, then=-F("amount")),
        When(Q(kind__in=decreases) & ~reversal, then=-F("amount")),
        When(Q(kind__in=decreases) & reversal, then=F("amount")),
        default=0,
        output_field=TOTAL,
    )


def build_statement(entries, *, increases, decreases, applies_to, day_from, day_to):
    """Opening balance, dated lines with a running balance and the closing balance.

    `entries` holds every posted entry of one partner. Entries of kind `apply_credit` are skipped.
    """
    rows = (
        entries.exclude(kind="apply_credit")
        .annotate(effect=signed_effect(increases, decreases))
        .filter(journal__entry_date__lte=day_to)
    )
    before = rows.filter(journal__entry_date__lt=day_from).aggregate(
        total=Sum("effect", default=0, output_field=TOTAL)
    )["total"]
    window = list(
        rows.filter(journal__entry_date__gte=day_from)
        .select_related("journal")
        .select_related(applies_to)
        .order_by("journal__entry_date", "created_at", "id")[: MAX_STATEMENT_LINES + 1]
    )
    if len(window) > MAX_STATEMENT_LINES:
        raise serializers.ValidationError(
            f"This statement has more than {MAX_STATEMENT_LINES:,} lines. Narrow the dates."
        )
    with localcontext() as context:
        context.prec = 48
        balance = Decimal(before)
        lines = []
        for row in window:
            balance += row.effect
            target = getattr(row, applies_to)
            label = row.get_kind_display()
            lines.append(
                {
                    "entry_id": row.pk,
                    "date": row.journal.entry_date,
                    "kind": f"Reversal: {label}" if row.reverses_id else label,
                    "reference": row.reference,
                    "applies_to": target.reference if target else "",
                    "due_date": row.due_date,
                    "increase": max(row.effect, Decimal(0)),
                    "decrease": max(-row.effect, Decimal(0)),
                    "balance": balance,
                }
            )
    return before, lines, balance


def partner_or_404(partner_id, company_id, role):
    return get_object_or_404(Partner.objects, pk=partner_id, company_id=company_id, **{role: True})


@contextmanager
def customer_statement_report(user, company_id, raw):
    """Shared by the JSON statement and its CSV export so the two cannot drift."""
    authorize_receivables(user, company_id)
    values = validate(CustomerStatementQuery, raw)
    with report_scope(user, company_id) as member:
        get_object_or_404(ReceivableSetup.objects, company_id=company_id)
        ledger = ledger_for(member.company)
        customer = partner_or_404(values["customer_id"], company_id, "is_customer")
        entries = (
            ReceivableEntry.objects.filter(company_id=company_id, journal__status="posted")
            .annotate(party=Coalesce("customer_id", "fulfillment__order__customer_id"))
            .filter(party=customer.pk)
        )
        opening, lines, closing = build_statement(
            entries,
            increases=["invoice", "refund"],
            decreases=["collection", "credit", "service_credit"],
            applies_to="invoice",
            day_from=values["from"],
            day_to=values["to"],
        )
        yield (
            member,
            customer,
            {
                "partner": customer,
                "currency": ledger.currency,
                "decimal_places": ledger.decimal_places,
                "from": values["from"],
                "to": values["to"],
                "opening_balance": opening,
                "lines": lines,
                "closing_balance": closing,
            },
        )


@contextmanager
def supplier_statement_report(user, company_id, raw):
    """Shared by the JSON statement and its CSV export so the two cannot drift."""
    authorize_payables(user, company_id)
    values = validate(SupplierStatementQuery, raw)
    with report_scope(user, company_id) as member:
        get_object_or_404(PayableSetup.objects, company_id=company_id)
        ledger = ledger_for(member.company)
        supplier = partner_or_404(values["supplier_id"], company_id, "is_supplier")
        entries = PayableEntry.objects.filter(
            company_id=company_id, journal__status="posted", supplier_id=supplier.pk
        )
        opening, lines, closing = build_statement(
            entries,
            increases=["bill", "refund"],
            decreases=["payment", "credit", "service_credit"],
            applies_to="bill",
            day_from=values["from"],
            day_to=values["to"],
        )
        yield (
            member,
            supplier,
            {
                "partner": supplier,
                "currency": ledger.currency,
                "decimal_places": ledger.decimal_places,
                "from": values["from"],
                "to": values["to"],
                "opening_balance": opening,
                "lines": lines,
                "closing_balance": closing,
            },
        )


class CustomerStatement(TenantAPIView):
    @extend_schema(
        operation_id="receivables_statement",
        parameters=query_parameters("customer_id"),
        responses={200: CustomerStatementRead, **ERRORS},
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        with customer_statement_report(request.user, company_id, raw) as (_, _, data):
            return Response(CustomerStatementRead(data).data)


class SupplierStatement(TenantAPIView):
    @extend_schema(
        operation_id="payables_statement",
        parameters=query_parameters("supplier_id"),
        responses={200: SupplierStatementRead, **ERRORS},
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        with supplier_statement_report(request.user, company_id, raw) as (_, _, data):
            return Response(SupplierStatementRead(data).data)
