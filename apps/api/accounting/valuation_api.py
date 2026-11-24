from datetime import date
from decimal import Decimal

from django.db.models import DecimalField, OuterRef, Subquery, Sum
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from masters.api import ERRORS, page_schema
from purchasing.models import StockMovement

from .api import AccountRead, ListQuery, validate
from .models import JournalLine, StockPosting, StockValuationSetup, StockValue
from .services import LedgerConflict, ledger_for, report_scope
from .valuation import activate
from .valuation_cutover import MAX_BUCKETS, cutover, snapshot


class ValuationInput(StrictInput, serializers.Serializer):
    inventory_account_id = serializers.UUIDField()
    clearing_account_id = serializers.UUIDField()
    issue_account_id = serializers.UUIDField()
    variance_account_id = serializers.UUIDField()


class ValuationSetupRead(serializers.ModelSerializer):
    cutover_date = serializers.SerializerMethodField()

    def get_cutover_date(self, obj) -> date | None:
        return cutover_date(obj)

    inventory_account = AccountRead(read_only=True)
    clearing_account = AccountRead(read_only=True)
    issue_account = AccountRead(read_only=True)
    variance_account = AccountRead(read_only=True)
    currency = serializers.CharField(source="ledger.currency", read_only=True)
    decimal_places = serializers.IntegerField(source="ledger.decimal_places", read_only=True)

    class Meta:
        model = StockValuationSetup
        fields = [
            "id",
            "currency",
            "decimal_places",
            "inventory_account",
            "clearing_account",
            "issue_account",
            "variance_account",
            "created_at",
            "cutover_date",
        ]
        read_only_fields = fields


def cutover_date(setup):
    if not setup.historical:
        return None
    return (
        StockPosting.objects.filter(setup=setup, is_cutover=True, finalized=True)
        .values_list("posting_date", flat=True)
        .first()
    )


class ValuationEnvelope(serializers.Serializer):
    setup = ValuationSetupRead(allow_null=True)
    has_stock_history = serializers.BooleanField()


def authorize(actor, company_id):
    require_permission(actor, company_id, "finance.read")
    require_permission(actor, company_id, "inventory.read")


def setups(company_id):
    return StockValuationSetup.objects.filter(company_id=company_id).select_related(
        "ledger", "inventory_account", "clearing_account", "issue_account", "variance_account"
    )


class ValuationSetupView(TenantAPIView):
    @extend_schema(
        operation_id="stock_valuation_setup", responses={200: ValuationEnvelope, **ERRORS}
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        return Response(
            ValuationEnvelope(
                {
                    "setup": setups(company_id).first(),
                    "has_stock_history": StockMovement.objects.filter(
                        company_id=company_id
                    ).exists(),
                }
            ).data
        )

    @extend_schema(
        operation_id="stock_valuation_activate",
        request=ValuationInput,
        responses={201: ValuationSetupRead, 200: ValuationSetupRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        row, created = activate(request.user, company_id, validate(ValuationInput, request.data))
        return Response(
            ValuationSetupRead(setups(company_id).get(pk=row.pk)).data,
            status=201 if created else 200,
        )


class CutoverBucketRead(serializers.Serializer):
    warehouse_id = serializers.UUIDField()
    item_id = serializers.UUIDField()
    warehouse_code = serializers.CharField(source="warehouse__code")
    item_code = serializers.CharField(source="item__code")
    unit_code = serializers.CharField(source="item__base_unit__code")
    quantity = serializers.DecimalField(max_digits=30, decimal_places=6)


class CutoverPreviewRead(serializers.Serializer):
    last_movement_id = serializers.UUIDField()
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    buckets = CutoverBucketRead(many=True)


class CutoverBucketInput(StrictInput, serializers.Serializer):
    warehouse_id = serializers.UUIDField()
    item_id = serializers.UUIDField()
    total_value = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(0))


class CutoverInput(StrictInput, serializers.Serializer):
    accounts = ValuationInput()
    last_movement_id = serializers.UUIDField()
    reference = serializers.CharField(max_length=160)
    offset_id = serializers.UUIDField()
    buckets = CutoverBucketInput(many=True, max_length=MAX_BUCKETS)


class ValuationCutoverView(TenantAPIView):
    @extend_schema(
        operation_id="stock_cutover_preview",
        responses={200: CutoverPreviewRead, **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        with report_scope(request.user, company_id) as member:
            if setups(company_id).exists():
                raise LedgerConflict("Stock valuation is already active.")
            ledger = ledger_for(member.company)
            last, buckets = snapshot(company_id)
            if last is None:
                raise LedgerConflict("This company has no stock history. Use standard activation.")
            return Response(
                CutoverPreviewRead(
                    {
                        "last_movement_id": last,
                        "currency": ledger.currency,
                        "decimal_places": ledger.decimal_places,
                        "buckets": buckets,
                    }
                ).data
            )

    @extend_schema(
        operation_id="stock_cutover_post",
        request=CutoverInput,
        responses={201: ValuationSetupRead, 200: ValuationSetupRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        row, created = cutover(request.user, company_id, **validate(CutoverInput, request.data))
        return Response(
            ValuationSetupRead(setups(company_id).get(pk=row.pk)).data,
            status=201 if created else 200,
        )


class PostingQuery(ListQuery):
    search = None
    receipt_id = serializers.UUIDField(required=False)
    document_id = serializers.UUIDField(required=False)


class PostingSummary(serializers.ModelSerializer):
    receipt_id = serializers.UUIDField(read_only=True, allow_null=True)
    document_id = serializers.UUIDField(read_only=True, allow_null=True)
    journal_id = serializers.UUIDField(read_only=True, allow_null=True)
    journal_number = serializers.CharField(source="journal.number", read_only=True, allow_null=True)
    source_number = serializers.SerializerMethodField()
    kind = serializers.SerializerMethodField()
    inventory_delta = serializers.DecimalField(max_digits=38, decimal_places=4, read_only=True)

    def get_source_number(self, obj) -> str:
        if obj.is_cutover:
            return obj.cutover_reference
        return obj.receipt.number if obj.receipt_id else obj.document.number

    def get_kind(self, obj) -> str:
        if obj.is_cutover:
            return "valuation_cutover"
        return "receipt" if obj.receipt_id else obj.document.kind

    class Meta:
        model = StockPosting
        fields = [
            "id",
            "receipt_id",
            "document_id",
            "source_number",
            "kind",
            "is_reversal",
            "posting_date",
            "journal_id",
            "journal_number",
            "inventory_delta",
            "clearing_delta",
            "created_at",
        ]
        read_only_fields = fields


class ValueRead(serializers.ModelSerializer):
    warehouse_code = serializers.CharField(source="warehouse.code", read_only=True)
    item_code = serializers.CharField(source="item.code", read_only=True)
    unit_code = serializers.SerializerMethodField()
    quantity = serializers.SerializerMethodField()

    def get_unit_code(self, obj) -> str:
        return obj.movement.unit.code if obj.movement_id else obj.item.base_unit.code

    def get_quantity(self, obj) -> str | None:
        return format(obj.movement.quantity, ".6f") if obj.movement_id else None

    class Meta:
        model = StockValue
        fields = [
            "id",
            "warehouse_code",
            "item_code",
            "unit_code",
            "quantity",
            "value_delta",
            "quantity_after",
            "value_after",
        ]
        read_only_fields = fields


class PostingRead(PostingSummary):
    entries = ValueRead(many=True, read_only=True)

    class Meta(PostingSummary.Meta):
        fields = [*PostingSummary.Meta.fields, "entries"]
        read_only_fields = fields


def postings(company_id):
    return (
        StockPosting.objects.filter(company_id=company_id, finalized=True)
        .select_related("receipt", "document", "journal")
        .annotate(inventory_delta=Sum("entries__value_delta", default=0))
    )


class PostingList(TenantAPIView):
    @extend_schema(
        operation_id="stock_postings_list",
        parameters=[PostingQuery],
        responses={200: page_schema("StockPostingPage", PostingSummary), **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        query = validate(PostingQuery, request.query_params.dict())
        rows = StockPosting.objects.filter(company_id=company_id, finalized=True)
        for key in ["receipt_id", "document_id"]:
            if key in query:
                rows = rows.filter(**{key: query[key]})
        # Paginate IDs before aggregating cost history.
        from rest_framework.pagination import PageNumberPagination

        pager = PageNumberPagination()
        ids = pager.paginate_queryset(rows.values_list("pk", flat=True), request)
        return pager.get_paginated_response(
            PostingSummary(postings(company_id).filter(pk__in=ids), many=True).data
        )


class PostingDetail(TenantAPIView):
    @extend_schema(operation_id="stock_postings_retrieve", responses={200: PostingRead, **ERRORS})
    def get(self, request, company_id, record_id):
        authorize(request.user, company_id)
        row = get_object_or_404(
            postings(company_id).prefetch_related(
                "entries__warehouse", "entries__item__base_unit", "entries__movement__unit"
            ),
            pk=record_id,
        )
        return Response(PostingRead(row).data)


class ValueQuery(StrictInput, serializers.Serializer):
    as_of = serializers.DateField()
    page = serializers.IntegerField(min_value=1, required=False)


class ValueBalanceRead(serializers.ModelSerializer):
    warehouse_code = serializers.CharField(source="warehouse.code", read_only=True)
    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    unit_code = serializers.SerializerMethodField()

    def get_unit_code(self, obj) -> str:
        return obj.movement.unit.code if obj.movement_id else obj.item.base_unit.code

    class Meta:
        model = StockValue
        fields = [
            "id",
            "warehouse_code",
            "item_code",
            "item_name",
            "unit_code",
            "quantity_after",
            "value_after",
        ]
        read_only_fields = fields


class ValueReportRead(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = ValueBalanceRead(many=True)
    as_of = serializers.DateField()
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    total_value = serializers.DecimalField(max_digits=38, decimal_places=4)
    ledger_value = serializers.DecimalField(max_digits=38, decimal_places=4)
    difference = serializers.DecimalField(max_digits=38, decimal_places=4)


class ValueReport(TenantAPIView):
    @extend_schema(
        operation_id="stock_valuation_report",
        parameters=[ValueQuery],
        responses={200: ValueReportRead, **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        query = validate(ValueQuery, request.query_params.dict())
        with report_scope(request.user, company_id):
            authorize(request.user, company_id)
            setup = get_object_or_404(setups(company_id))
            earliest = cutover_date(setup)
            if earliest and query["as_of"] < earliest:
                raise LedgerConflict(
                    "Valuation reports start on the historical inventory cutover date."
                )
            rows = StockValue.objects.filter(
                company_id=company_id,
                posting__finalized=True,
                posting__posting_date__lte=query["as_of"],
            )
            recent = (
                rows.filter(warehouse_id=OuterRef("warehouse_id"), item_id=OuterRef("item_id"))
                .order_by("-id")
                .values("id")[:1]
            )
            balances = (
                rows.filter(id=Subquery(recent), quantity_after__gt=0)
                .select_related("warehouse", "item__base_unit", "movement__unit")
                .order_by("warehouse__code", "item__code", "id")
            )
            total = balances.aggregate(
                total=Sum("value_after", output_field=DecimalField(max_digits=38, decimal_places=4))
            )["total"] or Decimal(0)
            from decimal import localcontext

            from django.db.models import F

            ledger = JournalLine.objects.filter(
                company_id=company_id,
                account_id=setup.inventory_account_id,
                journal__status="posted",
                journal__entry_date__lte=query["as_of"],
            ).aggregate(
                total=Sum(
                    F("debit") - F("credit"),
                    output_field=DecimalField(max_digits=38, decimal_places=4),
                )
            )["total"] or Decimal(0)
            from rest_framework.pagination import PageNumberPagination

            pager = PageNumberPagination()
            page = pager.paginate_queryset(balances, request)
            with localcontext() as context:
                context.prec = 50
                difference = total - ledger
            return Response(
                ValueReportRead(
                    {
                        "count": pager.page.paginator.count,
                        "next": pager.get_next_link(),
                        "previous": pager.get_previous_link(),
                        "results": page,
                        "as_of": query["as_of"],
                        "currency": setup.ledger.currency,
                        "decimal_places": setup.ledger.decimal_places,
                        "total_value": total,
                        "ledger_value": ledger,
                        "difference": difference,
                    }
                ).data
            )
