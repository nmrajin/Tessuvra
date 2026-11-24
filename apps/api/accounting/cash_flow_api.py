"""Cash movement in selected ledger accounts, classified by counterpart accounts."""

from decimal import Decimal, localcontext
from itertools import groupby
from operator import itemgetter

from django.db.models import F, Q, Sum
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from foundation.api import StrictInput, TenantAPIView
from masters.api import ERRORS

from .api import MONEY, validate
from .models import Account, JournalLine
from .services import ledger_for, report_scope
from .statement_api import StatementDates

CATEGORIES = ("operating", "investing", "financing")
REVIEW_LIMIT = 20


class CashFlowClassification(StrictInput, serializers.Serializer):
    account_id = serializers.UUIDField()
    category = serializers.ChoiceField(choices=CATEGORIES)


class CashFlowInput(StatementDates):
    cash_account_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=50
    )
    classifications = CashFlowClassification(many=True, required=False, max_length=200)

    def validate(self, attrs):
        super().validate(attrs)
        cash = attrs["cash_account_ids"]
        counterparts = [item["account_id"] for item in attrs.get("classifications", [])]
        if len(set(cash + counterparts)) != len(cash) + len(counterparts):
            raise serializers.ValidationError("Select each account once.")
        return attrs


class CashFlowGroupRead(serializers.Serializer):
    receipts = serializers.DecimalField(max_digits=38, decimal_places=4)
    payments = serializers.DecimalField(max_digits=38, decimal_places=4)
    net = serializers.DecimalField(max_digits=38, decimal_places=4)
    journal_count = serializers.IntegerField()


class CashFlowJournalRead(serializers.Serializer):
    id = serializers.UUIDField()
    number = serializers.CharField()
    entry_date = serializers.DateField()
    amount = serializers.DecimalField(max_digits=38, decimal_places=4)


class CashFlowRead(serializers.Serializer):
    starts_on = serializers.DateField()
    ends_on = serializers.DateField()
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    opening = serializers.DecimalField(max_digits=38, decimal_places=4)
    closing = serializers.DecimalField(max_digits=38, decimal_places=4)
    net_change = serializers.DecimalField(max_digits=38, decimal_places=4)
    difference = serializers.DecimalField(max_digits=38, decimal_places=4)
    operating = CashFlowGroupRead()
    investing = CashFlowGroupRead()
    financing = CashFlowGroupRead()
    unclassified = CashFlowGroupRead()
    unclassified_journals = CashFlowJournalRead(many=True)


def account_selection(company_id, inputs):
    cash = set(inputs["cash_account_ids"])
    categories = {
        rule["account_id"]: rule["category"] for rule in inputs.get("classifications", [])
    }
    selected = cash | categories.keys()
    kinds = dict(
        Account.objects.filter(company_id=company_id, pk__in=selected).values_list("pk", "kind")
    )
    if kinds.keys() != selected:
        raise serializers.ValidationError("All selected accounts must belong to this company.")
    if any(kinds[account_id] != Account.Kind.ASSET for account_id in cash):
        raise serializers.ValidationError("Cash accounts must be asset accounts.")
    return cash, categories


def cash_flow(company_id, inputs):
    cash, categories = account_selection(company_id, inputs)
    start, end = inputs["starts_on"], inputs["ends_on"]
    signed = F("debit") - F("credit")
    posted_lines = JournalLine.objects.filter(
        company_id=company_id,
        journal__company_id=company_id,
        journal__status="posted",
    )
    cash_lines = posted_lines.filter(account_id__in=cash, journal__entry_date__lte=end)
    balances = cash_lines.aggregate(
        opening=Sum(signed, filter=Q(journal__entry_date__lt=start), default=0, output_field=MONEY),
        closing=Sum(signed, default=0, output_field=MONEY),
    )
    movements = (
        cash_lines.filter(journal__entry_date__gte=start)
        .values("journal_id")
        .annotate(net=Sum(signed, output_field=MONEY))
        .exclude(net=0)
        .order_by()
        .values("journal_id")
    )
    rows = (
        posted_lines.filter(journal_id__in=movements)
        .values("journal_id", "journal__entry_date", "journal__number", "account_id")
        .annotate(net=Sum(signed, output_field=MONEY))
        .exclude(net=0)
        .order_by("-journal__entry_date", "-journal__number", "journal_id", "account_id")
    )
    groups = {
        category: {
            "receipts": Decimal(0),
            "payments": Decimal(0),
            "net": Decimal(0),
            "journal_count": 0,
        }
        for category in (*CATEGORIES, "unclassified")
    }
    review = []
    for journal_id, lines in groupby(rows.iterator(), key=itemgetter("journal_id")):
        amount = Decimal(0)
        applied = set()
        for line in lines:
            account_id = line["account_id"]
            if account_id in cash:
                amount += line["net"]
            else:
                applied.add(categories.get(account_id))
        category = next(iter(applied)) if len(applied) == 1 else None
        group = groups[category or "unclassified"]
        group["net"] += amount
        group["receipts"] += max(amount, 0)
        group["payments"] += max(-amount, 0)
        group["journal_count"] += 1
        if category is None and len(review) < REVIEW_LIMIT:
            review.append(
                {
                    "id": journal_id,
                    "number": line["journal__number"],
                    "entry_date": line["journal__entry_date"],
                    "amount": amount,
                }
            )
    net_change = balances["closing"] - balances["opening"]
    return {
        **balances,
        **groups,
        "net_change": net_change,
        "difference": net_change - sum(group["net"] for group in groups.values()),
        "unclassified_journals": review,
    }


class CashFlow(TenantAPIView):
    @extend_schema(
        operation_id="cash_flow",
        description="Read-only report of posted cash movements for the selected ledger accounts.",
        request=CashFlowInput,
        responses={200: CashFlowRead, **ERRORS},
    )
    def post(self, request, company_id):
        with report_scope(request.user, company_id) as member, localcontext() as context:
            context.prec = 48
            inputs = validate(CashFlowInput, request.data)
            ledger = ledger_for(member.company)
            result = {
                **cash_flow(company_id, inputs),
                "starts_on": inputs["starts_on"],
                "ends_on": inputs["ends_on"],
                "currency": ledger.currency,
                "decimal_places": ledger.decimal_places,
            }
            return Response(CashFlowRead(result).data)
