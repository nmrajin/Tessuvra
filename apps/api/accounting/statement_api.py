"""Income statement and balance sheet generated from the posted company ledger."""

from decimal import Decimal, localcontext

from django.db.models import F, Q, Sum
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from foundation.api import StrictInput, TenantAPIView
from masters.api import ERRORS

from .api import MONEY, validate
from .models import Account, JournalLine
from .services import ledger_for, report_scope


class StatementDates(StrictInput, serializers.Serializer):
    starts_on = serializers.DateField()
    ends_on = serializers.DateField()

    def validate(self, attrs):
        if attrs["starts_on"] > attrs["ends_on"]:
            raise serializers.ValidationError("The start date must be on or before the end date.")
        return attrs


class StatementAccountRead(serializers.Serializer):
    account_id = serializers.UUIDField()
    code = serializers.CharField()
    name = serializers.CharField()
    is_active = serializers.BooleanField()
    amount = serializers.DecimalField(max_digits=38, decimal_places=4)


class StatementGroupRead(serializers.Serializer):
    accounts = StatementAccountRead(many=True)
    total = serializers.DecimalField(max_digits=38, decimal_places=4)


class IncomeStatementRead(serializers.Serializer):
    income = StatementGroupRead()
    expenses = StatementGroupRead()
    net_income = serializers.DecimalField(max_digits=38, decimal_places=4)


class BalanceSheetRead(serializers.Serializer):
    assets = StatementGroupRead()
    liabilities = StatementGroupRead()
    equity = StatementGroupRead()
    unclosed_earnings = serializers.DecimalField(max_digits=38, decimal_places=4)
    total_equity = serializers.DecimalField(max_digits=38, decimal_places=4)
    total_liabilities_and_equity = serializers.DecimalField(max_digits=38, decimal_places=4)
    difference = serializers.DecimalField(max_digits=38, decimal_places=4)


class FinancialStatementsRead(serializers.Serializer):
    starts_on = serializers.DateField()
    ends_on = serializers.DateField()
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    income_statement = IncomeStatementRead()
    balance_sheet = BalanceSheetRead()


def posted_account_totals(company_id, starts_on, ends_on):
    signed = F("debit") - F("credit")
    return (
        JournalLine.objects.filter(
            company_id=company_id,
            journal__status="posted",
            journal__entry_date__lte=ends_on,
        )
        .values(
            "account_id",
            "account__code",
            "account__name",
            "account__kind",
            "account__is_active",
        )
        .annotate(
            balance=Sum(signed, output_field=MONEY),
            activity=Sum(
                signed,
                filter=Q(journal__entry_date__gte=starts_on),
                default=0,
                output_field=MONEY,
            ),
        )
        .order_by("account__code", "account_id")
    )


def financial_statements(company_id, dates):
    groups = {kind: {"accounts": [], "total": Decimal(0)} for kind in Account.Kind.values}
    unclosed_earnings = Decimal(0)
    for row in posted_account_totals(company_id, **dates):
        kind = row["account__kind"]
        if kind in (Account.Kind.INCOME, Account.Kind.EXPENSE):
            unclosed_earnings -= row["balance"]
            amount = -row["activity"] if kind == Account.Kind.INCOME else row["activity"]
        else:
            amount = row["balance"] if kind == Account.Kind.ASSET else -row["balance"]
        if amount:
            group = groups[kind]
            group["total"] += amount
            group["accounts"].append(
                {
                    "account_id": row["account_id"],
                    "code": row["account__code"],
                    "name": row["account__name"],
                    "is_active": row["account__is_active"],
                    "amount": amount,
                }
            )
    income, expenses = groups["income"], groups["expense"]
    assets, liabilities, equity = groups["asset"], groups["liability"], groups["equity"]
    total_equity = equity["total"] + unclosed_earnings
    liabilities_and_equity = liabilities["total"] + total_equity
    return {
        "income_statement": {
            "income": income,
            "expenses": expenses,
            "net_income": income["total"] - expenses["total"],
        },
        "balance_sheet": {
            "assets": assets,
            "liabilities": liabilities,
            "equity": equity,
            "unclosed_earnings": unclosed_earnings,
            "total_equity": total_equity,
            "total_liabilities_and_equity": liabilities_and_equity,
            "difference": assets["total"] - liabilities_and_equity,
        },
    }


class FinancialStatements(TenantAPIView):
    @extend_schema(
        operation_id="financial_statements",
        parameters=[StatementDates],
        responses={200: FinancialStatementsRead, **ERRORS},
    )
    def get(self, request, company_id):
        with report_scope(request.user, company_id) as member, localcontext() as context:
            context.prec = 48
            dates = validate(StatementDates, request.query_params.dict())
            ledger = ledger_for(member.company)
            result = {
                **dates,
                **financial_statements(company_id, dates),
                "currency": ledger.currency,
                "decimal_places": ledger.decimal_places,
            }
            return Response(FinancialStatementsRead(result).data)
