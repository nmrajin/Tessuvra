"""General-ledger account activity: every posted line of one account between two dates.

Balances are signed debit minus credit. The closing balance at `to` equals the account's net in
the trial balance for the same date, because both read posted journals only (posted reversals are
posted journals of their own). Draft and cancelled journals never appear.
"""

from contextlib import contextmanager
from decimal import Decimal, localcontext

from django.db.models import DecimalField, Sum
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from foundation.api import StrictInput, TenantAPIView
from masters.api import ERRORS

from .api import validate
from .models import Account, JournalEntry, JournalLine
from .services import ledger_for, report_scope

MAX_ACTIVITY_LINES = 5000
TOTAL = DecimalField(max_digits=38, decimal_places=4)
DEBIT_NORMAL = {"asset", "expense"}


def check_range(self, attrs):
    if attrs["from"] > attrs["to"]:
        raise serializers.ValidationError({"from": "The start date cannot be after the end date."})
    return attrs


ActivityQuery = type(
    "ActivityQuery",
    (StrictInput, serializers.Serializer),
    {
        "from": serializers.DateField(),
        "to": serializers.DateField(),
        "validate": check_range,
    },
)


def query_parameters():
    return [
        OpenApiParameter("from", OpenApiTypes.DATE, required=True),
        OpenApiParameter("to", OpenApiTypes.DATE, required=True),
    ]


class ActivityAccount(serializers.Serializer):
    id = serializers.UUIDField()
    code = serializers.CharField()
    name = serializers.CharField()
    kind = serializers.CharField()
    is_active = serializers.BooleanField()


class ActivityLine(serializers.Serializer):
    journal_id = serializers.UUIDField()
    number = serializers.CharField(allow_null=True)
    entry_date = serializers.DateField()
    origin = serializers.CharField()
    reference = serializers.CharField()
    description = serializers.CharField()
    memo = serializers.CharField()
    debit = serializers.DecimalField(max_digits=38, decimal_places=4)
    credit = serializers.DecimalField(max_digits=38, decimal_places=4)
    balance = serializers.DecimalField(max_digits=38, decimal_places=4)
    reverses_id = serializers.UUIDField(allow_null=True)
    reversal_id = serializers.UUIDField(allow_null=True)


AccountActivityRead = type(
    "AccountActivityRead",
    (serializers.Serializer,),
    {
        "account": ActivityAccount(),
        "normal_balance": serializers.ChoiceField(choices=["debit", "credit"]),
        "currency": serializers.CharField(),
        "decimal_places": serializers.IntegerField(),
        "from": serializers.DateField(),
        "to": serializers.DateField(),
        "opening_balance": serializers.DecimalField(max_digits=38, decimal_places=4),
        "lines": ActivityLine(many=True),
        "total_debits": serializers.DecimalField(max_digits=38, decimal_places=4),
        "total_credits": serializers.DecimalField(max_digits=38, decimal_places=4),
        "closing_balance": serializers.DecimalField(max_digits=38, decimal_places=4),
    },
)


@contextmanager
def account_activity_report(user, company_id, account_id, raw):
    """Shared by the JSON report and its CSV export so the two cannot drift."""
    with report_scope(user, company_id) as member:
        values = validate(ActivityQuery, raw)
        day_from, day_to = values["from"], values["to"]
        ledger = ledger_for(member.company)
        account = get_object_or_404(Account.objects, pk=account_id, company_id=company_id)
        posted = JournalLine.objects.filter(
            company_id=company_id, account=account, journal__status="posted"
        )
        before = posted.filter(journal__entry_date__lt=day_from).aggregate(
            debit=Sum("debit", default=0, output_field=TOTAL),
            credit=Sum("credit", default=0, output_field=TOTAL),
        )
        rows = list(
            posted.filter(journal__entry_date__gte=day_from, journal__entry_date__lte=day_to)
            .select_related("journal")
            .order_by(
                "journal__entry_date",
                "journal__number",
                "journal__created_at",
                "journal_id",
                "position",
            )[: MAX_ACTIVITY_LINES + 1]
        )
        if len(rows) > MAX_ACTIVITY_LINES:
            raise serializers.ValidationError(
                f"This account has more than {MAX_ACTIVITY_LINES:,} lines in this range. "
                "Narrow the dates."
            )
        reversals = dict(
            JournalEntry.objects.filter(
                company_id=company_id,
                status="posted",
                reverses_id__in={row.journal_id for row in rows},
            ).values_list("reverses_id", "id")
        )
        with localcontext() as context:
            context.prec = 48
            opening = Decimal(before["debit"]) - Decimal(before["credit"])
            balance = opening
            debits = credits = Decimal(0)
            lines = []
            for row in rows:
                balance += row.debit - row.credit
                debits += row.debit
                credits += row.credit
                journal = row.journal
                lines.append(
                    {
                        "journal_id": journal.pk,
                        "number": journal.number,
                        "entry_date": journal.entry_date,
                        "origin": journal.origin,
                        "reference": journal.reference,
                        "description": journal.description,
                        "memo": row.memo,
                        "debit": row.debit,
                        "credit": row.credit,
                        "balance": balance,
                        "reverses_id": journal.reverses_id,
                        "reversal_id": reversals.get(journal.pk),
                    }
                )
        yield (
            member,
            account,
            {
                "account": account,
                "normal_balance": "debit" if account.kind in DEBIT_NORMAL else "credit",
                "currency": ledger.currency,
                "decimal_places": ledger.decimal_places,
                "from": day_from,
                "to": day_to,
                "opening_balance": opening,
                "lines": lines,
                "total_debits": debits,
                "total_credits": credits,
                "closing_balance": balance,
            },
        )


class AccountActivity(TenantAPIView):
    @extend_schema(
        operation_id="account_activity",
        parameters=query_parameters(),
        responses={200: AccountActivityRead, **ERRORS},
    )
    def get(self, request, company_id, record_id):
        raw = request.query_params.dict()
        with account_activity_report(request.user, company_id, record_id, raw) as (_, _, data):
            return Response(AccountActivityRead(data).data)
