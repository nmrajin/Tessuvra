from decimal import Decimal, localcontext

from django.db.models import Case, DecimalField, F, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from masters.api import ERRORS, page_schema
from purchasing.models import GoodsReceipt, ReceiptLine, StockDocument

from .api import AccountRead, ListQuery, validate
from .models import JournalLine, PayableEntry, PayableSetup, StockPosting
from .payables import active, configure, post, reverse, settlement_effect, source_cost
from .services import ledger_for, report_scope

TOTAL = DecimalField(max_digits=38, decimal_places=4)


class PayableSetupInput(StrictInput, serializers.Serializer):
    payable_account_id = serializers.UUIDField()
    service_account_id = serializers.UUIDField()
    variance_account_id = serializers.UUIDField()
    bank_account_id = serializers.UUIDField()


class PayableSetupRead(serializers.ModelSerializer):
    payable_account = AccountRead(read_only=True)
    service_account = AccountRead(read_only=True)
    variance_account = AccountRead(read_only=True)
    bank_account = AccountRead(read_only=True)

    class Meta:
        model = PayableSetup
        fields = ["id", "payable_account", "service_account", "variance_account", "bank_account"]
        read_only_fields = fields


class PayableSetupEnvelope(serializers.Serializer):
    setup = PayableSetupRead(allow_null=True)


class PayableInput(StrictInput, serializers.Serializer):
    kind = serializers.ChoiceField(choices=PayableEntry.Kind.choices)
    source_id = serializers.UUIDField()
    client_token = serializers.UUIDField()
    reference = serializers.CharField(max_length=100)
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))
    note = serializers.CharField(max_length=1000, default="", allow_blank=True)
    due_date = serializers.DateField(required=False)


class PayableReverseInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    note = serializers.CharField(max_length=1000)


class PayableQuery(ListQuery):
    kind = serializers.ChoiceField(choices=PayableEntry.Kind.choices, required=False)
    bill_id = serializers.UUIDField(required=False)


class PayableRead(serializers.ModelSerializer):
    entry_date = serializers.DateField(source="journal.entry_date", read_only=True)
    currency = serializers.CharField(source="journal.ledger.currency", read_only=True)
    decimal_places = serializers.IntegerField(
        source="journal.ledger.decimal_places", read_only=True
    )
    number = serializers.CharField(source="journal.number", read_only=True)
    receipt_number = serializers.CharField(source="receipt.number", read_only=True)
    journal_id = serializers.UUIDField(read_only=True)
    receipt_id = serializers.UUIDField(read_only=True)
    bill_id = serializers.UUIDField(read_only=True, allow_null=True)
    reverses_id = serializers.UUIDField(read_only=True, allow_null=True)
    reversal_id = serializers.UUIDField(read_only=True, allow_null=True, source="reversal.pk")
    outstanding = serializers.DecimalField(
        max_digits=38, decimal_places=4, read_only=True, allow_null=True
    )

    class Meta:
        model = PayableEntry
        fields = [
            "id",
            "kind",
            "entry_date",
            "currency",
            "decimal_places",
            "number",
            "supplier_name",
            "reference",
            "receipt_id",
            "receipt_number",
            "bill_id",
            "amount",
            "accrual",
            "service_cost",
            "outstanding",
            "due_date",
            "note",
            "journal_id",
            "reverses_id",
            "reversal_id",
        ]
        read_only_fields = fields


class ReceiptMatchLine(serializers.Serializer):
    item = serializers.CharField()
    quantity = serializers.DecimalField(max_digits=18, decimal_places=6)
    unit = serializers.CharField()


class ReceiptMatchRead(serializers.Serializer):
    id = serializers.UUIDField()
    number = serializers.CharField()
    supplier_name = serializers.CharField()
    accrual = serializers.DecimalField(max_digits=38, decimal_places=4)
    service_cost = serializers.DecimalField(max_digits=38, decimal_places=4)
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    lines = ReceiptMatchLine(many=True)
    active_bill_id = serializers.UUIDField(allow_null=True)


class PendingCreditRead(serializers.Serializer):
    id = serializers.UUIDField()
    number = serializers.CharField()
    created_at = serializers.DateTimeField()


class PayableSummaryRead(serializers.Serializer):
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    total = serializers.DecimalField(max_digits=38, decimal_places=4)
    ledger_total = serializers.DecimalField(max_digits=38, decimal_places=4)
    difference = serializers.DecimalField(max_digits=38, decimal_places=4)


def authorize(actor, company_id):
    require_permission(actor, company_id, "finance.read")
    require_permission(actor, company_id, "payables.read")


def setup_rows(company_id):
    return PayableSetup.objects.filter(company_id=company_id).select_related(
        "payable_account",
        "service_account",
        "variance_account",
        "bank_account",
    )


def payable_rows(company_id):
    return PayableEntry.objects.filter(company_id=company_id, journal__status="posted")


def details(rows):
    settlements = PayableEntry.objects.filter(bill_id=OuterRef("id"), journal__status="posted")
    settled = (
        settlements.order_by()
        .values("bill_id")
        .annotate(total=Sum(settlement_effect(), output_field=TOTAL))
        .values("total")
    )
    return rows.select_related("journal__ledger", "reversal", "receipt").annotate(
        outstanding=Case(
            When(
                kind="bill",
                reverses__isnull=True,
                reversal__isnull=True,
                then=F("amount")
                - Coalesce(
                    Subquery(settled, output_field=TOTAL), Value(Decimal(0)), output_field=TOTAL
                ),
            ),
            default=None,
            output_field=TOTAL,
        )
    )


class PayableSetupView(TenantAPIView):
    @extend_schema(operation_id="payables_setup", responses={200: PayableSetupEnvelope, **ERRORS})
    def get(self, request, company_id):
        authorize(request.user, company_id)
        return Response(PayableSetupEnvelope({"setup": setup_rows(company_id).first()}).data)

    @extend_schema(
        operation_id="payables_configure",
        request=PayableSetupInput,
        responses={200: PayableSetupRead, 201: PayableSetupRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        setup, created = configure(
            request.user, company_id, validate(PayableSetupInput, request.data)
        )
        return Response(PayableSetupRead(setup).data, status=201 if created else 200)


class PayableList(TenantAPIView):
    @extend_schema(
        operation_id="payables_list",
        parameters=[PayableQuery],
        responses={200: page_schema("PayablePage", PayableRead), **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        query = validate(PayableQuery, request.query_params.dict())
        rows = payable_rows(company_id)
        if search := query.get("search"):
            rows = rows.filter(
                Q(reference__icontains=search)
                | Q(supplier_name__icontains=search)
                | Q(journal__number__icontains=search)
                | Q(receipt__number__icontains=search)
            )
        if kind := query.get("kind"):
            rows = rows.filter(kind=kind)
        if bill_id := query.get("bill_id"):
            rows = rows.filter(Q(bill_id=bill_id) | Q(pk=bill_id))
        pager = PageNumberPagination()
        ids = pager.paginate_queryset(rows.values_list("pk", flat=True), request)
        return pager.get_paginated_response(
            PayableRead(details(rows.filter(pk__in=ids)), many=True).data
        )

    @extend_schema(
        operation_id="payables_post",
        request=PayableInput,
        responses={200: PayableRead, 201: PayableRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        row, created = post(request.user, company_id, **validate(PayableInput, request.data))
        return Response(
            PayableRead(details(payable_rows(company_id)).get(pk=row.pk)).data,
            status=201 if created else 200,
        )


class PayableDetail(TenantAPIView):
    @extend_schema(operation_id="payables_retrieve", responses={200: PayableRead, **ERRORS})
    def get(self, request, company_id, record_id):
        authorize(request.user, company_id)
        return Response(
            PayableRead(get_object_or_404(details(payable_rows(company_id)), pk=record_id)).data
        )


class PayableReverse(TenantAPIView):
    @extend_schema(
        operation_id="payables_reverse",
        request=PayableReverseInput,
        responses={200: PayableRead, 201: PayableRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        authorize(request.user, company_id)
        row, created = reverse(
            request.user, company_id, record_id, **validate(PayableReverseInput, request.data)
        )
        return Response(
            PayableRead(details(payable_rows(company_id)).get(pk=row.pk)).data,
            status=201 if created else 200,
        )


class PayableReceipt(TenantAPIView):
    @extend_schema(
        operation_id="payables_receipt_match", responses={200: ReceiptMatchRead, **ERRORS}
    )
    def get(self, request, company_id, record_id):
        authorize(request.user, company_id)
        with report_scope(request.user, company_id) as member, localcontext() as context:
            context.prec = 48
            receipt = get_object_or_404(
                GoodsReceipt.objects.select_related("order"),
                company_id=company_id,
                pk=record_id,
                reversed_at__isnull=True,
            )
            ledger = ledger_for(member.company)
            accrual, service, _, lines = source_cost(ledger, receipt)
            return Response(
                ReceiptMatchRead(
                    {
                        "id": receipt.pk,
                        "number": receipt.number,
                        "supplier_name": receipt.order.supplier_snapshot["name"],
                        "accrual": accrual,
                        "service_cost": service,
                        "currency": ledger.currency,
                        "decimal_places": ledger.decimal_places,
                        "lines": [
                            {
                                "item": line.order_line.snapshot["item_name"],
                                "quantity": line.quantity,
                                "unit": line.unit.code,
                            }
                            for line in lines
                        ],
                        "active_bill_id": active(payable_rows(company_id))
                        .filter(receipt=receipt, kind="bill")
                        .values_list("id", flat=True)
                        .first(),
                    }
                ).data
            )


class PendingCredits(TenantAPIView):
    @extend_schema(
        operation_id="payables_pending_credits",
        parameters=[OpenApiParameter("page", int)],
        responses={200: page_schema("PendingCreditPage", PendingCreditRead), **ERRORS},
    )
    def get(self, request, company_id, record_id):
        authorize(request.user, company_id)
        bill = get_object_or_404(active(payable_rows(company_id)).filter(kind="bill"), pk=record_id)
        credited = (
            active(payable_rows(company_id))
            .filter(bill=bill, kind="credit")
            .values("stock_return_id")
        )
        returns = StockDocument.objects.filter(
            company_id=company_id,
            receipt_id=bill.receipt_id,
            kind="supplier_return",
            reversed_at__isnull=True,
        ).exclude(pk__in=credited)
        pager = PageNumberPagination()
        rows = pager.paginate_queryset(returns, request)
        return pager.get_paginated_response(PendingCreditRead(rows, many=True).data)


class PayableSummary(TenantAPIView):
    @extend_schema(
        operation_id="payables_reconciliation", responses={200: PayableSummaryRead, **ERRORS}
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        with report_scope(request.user, company_id) as member, localcontext() as context:
            context.prec = 48
            setup = get_object_or_404(PayableSetup.objects, company_id=company_id)
            ledger = ledger_for(member.company)
            total = payable_rows(company_id).aggregate(
                total=Sum(
                    Case(
                        When(
                            Q(kind="bill", reverses__isnull=True)
                            | (~Q(kind="bill") & Q(reverses__isnull=False)),
                            then=F("amount"),
                        ),
                        default=-F("amount"),
                        output_field=TOTAL,
                    ),
                    default=0,
                    output_field=TOTAL,
                )
            )["total"]
            ledger_total = JournalLine.objects.filter(
                company_id=company_id, journal__status="posted", account_id=setup.payable_account_id
            ).aggregate(total=Sum(F("credit") - F("debit"), default=0, output_field=TOTAL))["total"]
            return Response(
                PayableSummaryRead(
                    {
                        "currency": ledger.currency,
                        "decimal_places": ledger.decimal_places,
                        "total": total,
                        "ledger_total": ledger_total,
                        "difference": total - ledger_total,
                    }
                ).data
            )


class BillableReceiptRead(serializers.ModelSerializer):
    name = serializers.CharField(source="order.supplier_snapshot.name", read_only=True)

    class Meta:
        model = GoodsReceipt
        fields = ["id", "number", "name", "created_at"]
        read_only_fields = fields


class BillableReceipts(TenantAPIView):
    @extend_schema(
        operation_id="payables_billable_receipts",
        parameters=[ListQuery],
        responses={200: page_schema("BillableReceiptPage", BillableReceiptRead), **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        query = validate(ListQuery, request.query_params.dict())
        billed = active(payable_rows(company_id)).filter(kind="bill").values("receipt_id")
        valued = StockPosting.objects.filter(
            company_id=company_id, is_reversal=False, finalized=True, receipt_id__isnull=False
        ).values("receipt_id")
        stock = ReceiptLine.objects.filter(company_id=company_id, item__kind="stock").values(
            "receipt_id"
        )
        receipts = (
            GoodsReceipt.objects.filter(company_id=company_id, reversed_at__isnull=True)
            .exclude(pk__in=billed)
            .filter(Q(pk__in=valued) | ~Q(pk__in=stock))
            .select_related("order")
        )
        if search := query.get("search"):
            receipts = receipts.filter(
                Q(number__icontains=search)
                | Q(order__number__icontains=search)
                | Q(order__supplier_snapshot__name__icontains=search)
            )
        pager = PageNumberPagination()
        rows = pager.paginate_queryset(receipts.order_by("-created_at", "id"), request)
        return pager.get_paginated_response(BillableReceiptRead(rows, many=True).data)
