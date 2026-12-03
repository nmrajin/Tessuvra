from contextlib import contextmanager
from decimal import Decimal, localcontext

from django.db.models import (
    Case,
    DecimalField,
    Exists,
    F,
    OuterRef,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from foundation.csv_import import ImportIssue, csv_rows, csv_template
from masters.api import ERRORS, page_schema
from purchasing.models import GoodsReceipt, ReceiptLine, StockDocument

from .aging import AgingBuckets, AgingQuery, aging_buckets
from .api import AccountRead, ListQuery, validate
from .models import (
    JournalLine,
    PayableEntry,
    PayableMatch,
    PayableOpening,
    PayableSetup,
    StockPosting,
)
from .payables import (
    CREDIT_GRANTS,
    SERVICE_CREDIT_GRANT,
    active_bills,
    bill_balance,
    configure,
    credit_balance,
    credit_source,
    credit_targets,
    matched_quantities,
    pay_many,
    pending_returns,
    post,
    post_matched_bill,
    post_service_credit,
    post_unmatched_bill,
    reverse,
    settle_credit,
    source_cost,
)
from .payables import (
    posted_entries as payable_rows,
)
from .payables_opening import (
    MAX_OPENING_INVOICES,
    OPENING_GRANT,
    import_opening,
    opening_block_reason,
    preview_opening_invoices,
)
from .services import ledger_for, report_scope
from .valuation import company_day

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
    kind = serializers.ChoiceField(choices=PayableEntry.Kind.choices[:3])
    source_id = serializers.UUIDField()
    client_token = serializers.UUIDField()
    reference = serializers.CharField(max_length=100)
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))
    note = serializers.CharField(max_length=1000, default="", allow_blank=True)
    due_date = serializers.DateField(required=False)
    bank_account_id = serializers.UUIDField(required=False)


class PaymentAllocationInput(StrictInput, serializers.Serializer):
    bill_id = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))


class AllocatedPaymentInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    supplier_id = serializers.UUIDField()
    reference = serializers.CharField(max_length=100)
    note = serializers.CharField(max_length=1000, default="", allow_blank=True)
    bank_account_id = serializers.UUIDField(required=False)
    allocations = PaymentAllocationInput(many=True, min_length=2, max_length=50)


class PayableReverseInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    note = serializers.CharField(max_length=1000)


class SupplierSettlementInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))
    note = serializers.CharField(max_length=1000, default="", allow_blank=True)


class SupplierRefundInput(SupplierSettlementInput):
    reference = serializers.CharField(max_length=100)
    bank_account_id = serializers.UUIDField(required=False)


class SupplierCreditInput(SupplierSettlementInput):
    target_id = serializers.UUIDField()


class MatchedLineInput(StrictInput, serializers.Serializer):
    receipt_line_id = serializers.UUIDField()
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal(".000001")
    )


class MatchedBillInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    reference = serializers.CharField(max_length=100)
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))
    due_date = serializers.DateField()
    note = serializers.CharField(max_length=1000, default="", allow_blank=True)
    lines = MatchedLineInput(many=True, min_length=1, max_length=50)


class UnmatchedBillInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    supplier_id = serializers.UUIDField()
    reference = serializers.CharField(max_length=100)
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))
    due_date = serializers.DateField()
    expense_account_id = serializers.UUIDField()
    note = serializers.CharField(max_length=1000, default="", allow_blank=True)


class SupplierServiceCreditInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    bill_id = serializers.UUIDField()
    reference = serializers.CharField(max_length=100)
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))
    account_id = serializers.UUIDField()
    note = serializers.CharField(max_length=1000)


class OpeningInvoiceInput(StrictInput, serializers.Serializer):
    """One opening row: an unpaid invoice (due date required) or a supplier credit (none)."""

    supplier_code = serializers.CharField(max_length=32)
    reference = serializers.CharField(max_length=100)
    kind = serializers.ChoiceField(
        choices=[("invoice", "Unpaid invoice"), ("credit", "Supplier credit")], default="invoice"
    )
    due_date = serializers.DateField(required=False, allow_null=True)
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))


class PayableOpeningInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    reference = serializers.CharField(max_length=100)
    entry_date = serializers.DateField()
    offset_account_id = serializers.UUIDField()
    control_total = serializers.DecimalField(
        max_digits=24, decimal_places=4, min_value=Decimal(".0001")
    )
    invoices = OpeningInvoiceInput(many=True, min_length=1, max_length=MAX_OPENING_INVOICES)


class OpeningCsvUpload(StrictInput, serializers.Serializer):
    file = serializers.FileField(max_length=255)


class OpeningPreviewInvoice(OpeningInvoiceInput):
    amount = serializers.CharField()


class OpeningCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    invoices = OpeningPreviewInvoice(many=True)
    invoice_total = serializers.CharField()
    credit_total = serializers.CharField()
    net_total = serializers.CharField()
    issues = ImportIssue(many=True)


def opening_batches(company_id):
    """Opening batches with the invoice and credit sub-totals behind their net control total."""
    posted = Q(bills__reverses__isnull=True)
    return PayableOpening.objects.filter(company_id=company_id).annotate(
        invoice_total=Sum(
            "bills__amount", filter=posted & Q(bills__kind="bill"), default=0, output_field=TOTAL
        ),
        credit_total=Sum(
            "bills__amount", filter=posted & Q(bills__kind="credit"), default=0, output_field=TOTAL
        ),
    )


class PayableOpeningRead(serializers.ModelSerializer):
    offset_account = AccountRead(read_only=True)
    invoice_total = serializers.DecimalField(max_digits=38, decimal_places=4, read_only=True)
    credit_total = serializers.DecimalField(max_digits=38, decimal_places=4, read_only=True)

    class Meta:
        model = PayableOpening
        fields = [
            "id",
            "entry_date",
            "reference",
            "offset_account",
            "control_total",
            "invoice_count",
            "credit_count",
            "invoice_total",
            "credit_total",
        ]
        read_only_fields = fields


class PayableOpeningStatus(serializers.Serializer):
    batch = PayableOpeningRead(allow_null=True)
    blocked_reason = serializers.CharField(allow_blank=True)
    posting_date = serializers.DateField()
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()


class PayableQuery(ListQuery):
    kind = serializers.ChoiceField(choices=PayableEntry.Kind.choices, required=False)
    bill_id = serializers.UUIDField(required=False)
    opening_id = serializers.UUIDField(required=False)


class PayableRead(serializers.ModelSerializer):
    entry_date = serializers.DateField(source="journal.entry_date", read_only=True)
    currency = serializers.CharField(source="journal.ledger.currency", read_only=True)
    decimal_places = serializers.IntegerField(
        source="journal.ledger.decimal_places", read_only=True
    )
    number = serializers.CharField(source="journal.number", read_only=True)
    receipt_number = serializers.CharField(source="receipt.number", read_only=True, allow_null=True)
    expense_account = AccountRead(read_only=True, allow_null=True)
    bank_account = AccountRead(read_only=True, allow_null=True)
    bank_account_id = serializers.UUIDField(read_only=True, allow_null=True)
    service_account = AccountRead(read_only=True, allow_null=True)
    service_account_id = serializers.UUIDField(read_only=True, allow_null=True)
    journal_id = serializers.UUIDField(read_only=True)
    receipt_id = serializers.UUIDField(read_only=True, allow_null=True)
    opening_id = serializers.UUIDField(read_only=True, allow_null=True)
    bill_id = serializers.UUIDField(read_only=True, allow_null=True)
    target_bill_id = serializers.UUIDField(read_only=True, allow_null=True)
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
            "opening_id",
            "expense_account",
            "bank_account",
            "bank_account_id",
            "service_account",
            "service_account_id",
            "has_matches",
            "bill_id",
            "target_bill_id",
            "amount",
            "accrual",
            "service_cost",
            "outstanding",
            "due_date",
            "note",
            "journal_id",
            "reverses_id",
            "reversal_id",
            "allocation_token",
        ]
        read_only_fields = fields


class AllocatedPaymentRead(serializers.Serializer):
    results = PayableRead(many=True)
    total = serializers.DecimalField(max_digits=38, decimal_places=4)


class PayableMatchRead(serializers.ModelSerializer):
    receipt_line_id = serializers.UUIDField(read_only=True)
    receipt_id = serializers.UUIDField(source="receipt_line.receipt_id", read_only=True)
    receipt_number = serializers.CharField(source="receipt_line.receipt.number", read_only=True)
    item = serializers.CharField(
        source="receipt_line.order_line.snapshot.item_name", read_only=True
    )
    unit = serializers.CharField(source="receipt_line.unit.code", read_only=True)

    class Meta:
        model = PayableMatch
        fields = [
            "receipt_line_id",
            "receipt_id",
            "receipt_number",
            "item",
            "unit",
            "quantity",
            "accrual",
            "service_cost",
        ]
        read_only_fields = fields


class PayableDetailRead(PayableRead):
    matches = PayableMatchRead(many=True, read_only=True)

    class Meta(PayableRead.Meta):
        fields = [*PayableRead.Meta.fields, "matches"]


class ReceiptMatchLine(serializers.Serializer):
    id = serializers.UUIDField()
    item = serializers.CharField()
    quantity = serializers.DecimalField(max_digits=18, decimal_places=6)
    remaining_quantity = serializers.DecimalField(max_digits=18, decimal_places=6)
    unit = serializers.CharField()


class ReceiptMatchRead(serializers.Serializer):
    id = serializers.UUIDField()
    number = serializers.CharField()
    supplier_name = serializers.CharField()
    supplier_id = serializers.UUIDField()
    accrual = serializers.DecimalField(max_digits=38, decimal_places=4)
    service_cost = serializers.DecimalField(max_digits=38, decimal_places=4)
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    lines = ReceiptMatchLine(many=True)
    active_bill_id = serializers.UUIDField(allow_null=True)
    has_matched_lines = serializers.BooleanField()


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


def details(rows, company_id):
    return rows.select_related(
        "journal__ledger",
        "reversal",
        "receipt",
        "expense_account",
        "bank_account",
        "service_account",
    ).annotate(
        outstanding=Case(
            When(
                kind="bill",
                reverses__isnull=True,
                reversal__isnull=True,
                then=bill_balance(payable_rows(company_id)),
            ),
            When(
                kind="credit",
                opening__isnull=False,
                reverses__isnull=True,
                reversal__isnull=True,
                then=credit_balance(payable_rows(company_id)),
            ),
            default=None,
            output_field=TOTAL,
        )
    )


def posting_response(company_id, row, created):
    current = details(payable_rows(company_id), company_id).get(pk=row.pk)
    return Response(PayableRead(current).data, status=201 if created else 200)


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


def payable_list_rows(company_id, query):
    """Shared by the JSON list and its CSV export so the two cannot drift."""
    rows = payable_rows(company_id)
    if search := query.get("search"):
        matching_receipts = PayableMatch.objects.filter(
            company_id=company_id,
            bill_id=OuterRef("pk"),
            receipt_line__receipt__number__icontains=search,
        )
        rows = rows.filter(
            Q(reference__icontains=search)
            | Q(supplier_name__icontains=search)
            | Q(journal__number__icontains=search)
            | Q(receipt__number__icontains=search)
            | Exists(matching_receipts)
        )
    if kind := query.get("kind"):
        rows = rows.filter(kind=kind)
    if bill_id := query.get("bill_id"):
        rows = rows.filter(Q(bill_id=bill_id) | Q(target_bill_id=bill_id) | Q(pk=bill_id))
    if opening_id := query.get("opening_id"):
        rows = rows.filter(opening_id=opening_id)
    return rows


class PayableList(TenantAPIView):
    @extend_schema(
        operation_id="payables_list",
        parameters=[PayableQuery],
        responses={200: page_schema("PayablePage", PayableRead), **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        query = validate(PayableQuery, request.query_params.dict())
        rows = payable_list_rows(company_id, query)
        pager = PageNumberPagination()
        ids = pager.paginate_queryset(rows.values_list("pk", flat=True), request)
        return pager.get_paginated_response(
            PayableRead(details(rows.filter(pk__in=ids), company_id), many=True).data
        )

    @extend_schema(
        operation_id="payables_post",
        request=PayableInput,
        responses={200: PayableRead, 201: PayableRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        row, created = post(request.user, company_id, **validate(PayableInput, request.data))
        return posting_response(company_id, row, created)


class AllocatedPaymentView(TenantAPIView):
    @extend_schema(
        operation_id="payables_payment_allocate",
        request=AllocatedPaymentInput,
        responses={201: AllocatedPaymentRead, 200: AllocatedPaymentRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, "payables.pay")
        rows, created = pay_many(
            request.user, company_id, **validate(AllocatedPaymentInput, request.data)
        )
        found = details(payable_rows(company_id), company_id).filter(pk__in=[r.pk for r in rows])
        by_id = {row.pk: row for row in found}
        ordered = [by_id[row.pk] for row in rows]
        total = sum((row.amount for row in ordered), Decimal(0))
        data = AllocatedPaymentRead({"results": ordered, "total": total}).data
        return Response(data, status=201 if created else 200)


class MatchedBillView(TenantAPIView):
    @extend_schema(
        operation_id="payables_post_matched_bill",
        request=MatchedBillInput,
        responses={200: PayableRead, 201: PayableRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        row, created = post_matched_bill(
            request.user, company_id, **validate(MatchedBillInput, request.data)
        )
        return posting_response(company_id, row, created)


class SupplierServiceCreditView(TenantAPIView):
    @extend_schema(
        operation_id="payables_service_credit",
        request=SupplierServiceCreditInput,
        responses={200: PayableRead, 201: PayableRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, SERVICE_CREDIT_GRANT)
        values = validate(SupplierServiceCreditInput, request.data)
        row, created = post_service_credit(
            request.user, company_id, values.pop("bill_id"), values.pop("client_token"), **values
        )
        return posting_response(company_id, row, created)


class UnmatchedBillView(TenantAPIView):
    @extend_schema(
        operation_id="payables_unmatched_bill_create",
        request=UnmatchedBillInput,
        responses={200: PayableRead, 201: PayableRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        row, created = post_unmatched_bill(
            request.user, company_id, **validate(UnmatchedBillInput, request.data)
        )
        return posting_response(company_id, row, created)


class PayableOpeningView(TenantAPIView):
    @extend_schema(
        operation_id="payables_opening_status", responses={200: PayableOpeningStatus, **ERRORS}
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        with report_scope(request.user, company_id) as member:
            setup = get_object_or_404(PayableSetup.objects, company_id=company_id)
            ledger = ledger_for(member.company)
            batch = opening_batches(company_id).select_related("offset_account").first()
            status = {
                "batch": batch,
                "blocked_reason": opening_block_reason(setup) if not batch else "",
                "posting_date": company_day(member.company),
                "currency": ledger.currency,
                "decimal_places": ledger.decimal_places,
            }
            return Response(PayableOpeningStatus(status).data)

    @extend_schema(
        operation_id="payables_opening_import",
        request=PayableOpeningInput,
        responses={200: PayableOpeningRead, 201: PayableOpeningRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        row, created = import_opening(
            request.user, company_id, **validate(PayableOpeningInput, request.data)
        )
        row = opening_batches(company_id).select_related("offset_account").get(pk=row.pk)
        return Response(PayableOpeningRead(row).data, status=201 if created else 200)


class PayableOpeningCsvView(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="payables_opening_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, OPENING_GRANT)
        return csv_template(OpeningInvoiceInput, "tessuvra-supplier-opening-template.csv")

    @extend_schema(
        operation_id="payables_opening_csv_preview",
        request=OpeningCsvUpload,
        responses={200: OpeningCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, OPENING_GRANT)
        upload = validate(OpeningCsvUpload, request.data)
        count, rows, issues = csv_rows(
            upload["file"], OpeningInvoiceInput, max_rows=MAX_OPENING_INVOICES
        )
        with report_scope(request.user, company_id) as member:
            require_permission(request.user, company_id, OPENING_GRANT)
            invoices, totals, invoice_issues = preview_opening_invoices(member.company, rows)
        issues.extend(invoice_issues)
        result = {
            "rows": count,
            "invoices": [] if issues else invoices,
            **totals,
            "issues": sorted(issues, key=lambda issue: issue["line"]),
        }
        return Response(OpeningCsvPreview(result).data)


class PayableDetail(TenantAPIView):
    @extend_schema(operation_id="payables_retrieve", responses={200: PayableDetailRead, **ERRORS})
    def get(self, request, company_id, record_id):
        authorize(request.user, company_id)
        rows = details(payable_rows(company_id), company_id).prefetch_related(
            "matches__receipt_line__receipt",
            "matches__receipt_line__order_line",
            "matches__receipt_line__unit",
        )
        return Response(PayableDetailRead(get_object_or_404(rows, pk=record_id)).data)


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
        return posting_response(company_id, row, created)


class SupplierRefund(TenantAPIView):
    @extend_schema(
        operation_id="payables_refund",
        request=SupplierRefundInput,
        responses={200: PayableRead, 201: PayableRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        authorize(request.user, company_id)
        row, created = settle_credit(
            request.user,
            company_id,
            "refund",
            record_id,
            **validate(SupplierRefundInput, request.data),
        )
        return posting_response(company_id, row, created)


class SupplierCreditApplication(TenantAPIView):
    @extend_schema(
        operation_id="payables_credit_application",
        request=SupplierCreditInput,
        responses={200: PayableRead, 201: PayableRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        authorize(request.user, company_id)
        row, created = settle_credit(
            request.user,
            company_id,
            "apply_credit",
            record_id,
            **validate(SupplierCreditInput, request.data),
        )
        return posting_response(company_id, row, created)

    @extend_schema(
        operation_id="payables_credit_targets",
        parameters=[ListQuery],
        responses={200: page_schema("SupplierCreditTargetPage", PayableRead), **ERRORS},
    )
    def get(self, request, company_id, record_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, CREDIT_GRANTS["apply_credit"])
        query = validate(ListQuery, request.query_params.dict())
        source = credit_source(company_id, record_id)
        rows = (
            credit_targets(company_id, source)
            .filter(outstanding__gt=0)
            .select_related("journal__ledger", "receipt", "reversal")
        )
        if source.outstanding >= 0:
            rows = rows.none()
        if search := query.get("search"):
            rows = rows.filter(
                Q(reference__icontains=search) | Q(journal__number__icontains=search)
            )
        pager = PageNumberPagination()
        page = pager.paginate_queryset(rows, request)
        return pager.get_paginated_response(PayableRead(page, many=True).data)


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
            billed = (
                active_bills(company_id)
                .filter(receipt=receipt, has_matches=False)
                .values_list("id", flat=True)
                .first()
            )
            allocated = matched_quantities(company_id, [line.pk for line in lines])
            return Response(
                ReceiptMatchRead(
                    {
                        "id": receipt.pk,
                        "number": receipt.number,
                        "supplier_name": receipt.order.supplier_snapshot["name"],
                        "supplier_id": receipt.order.supplier_id,
                        "accrual": accrual,
                        "service_cost": service,
                        "currency": ledger.currency,
                        "decimal_places": ledger.decimal_places,
                        "lines": [
                            {
                                "id": line.pk,
                                "item": line.order_line.snapshot["item_name"],
                                "quantity": line.quantity,
                                "remaining_quantity": Decimal(0)
                                if billed
                                else line.quantity - allocated.get(line.pk, Decimal(0)),
                                "unit": line.unit.code,
                            }
                            for line in lines
                        ],
                        "active_bill_id": billed,
                        "has_matched_lines": bool(allocated),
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
        bill = get_object_or_404(active_bills(company_id), pk=record_id)
        returns = pending_returns(bill)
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
                        When(kind="apply_credit", then=Value(0)),
                        When(
                            Q(kind__in=["bill", "refund"], reverses__isnull=True)
                            | (
                                Q(kind__in=["credit", "payment", "service_credit"])
                                & Q(reverses__isnull=False)
                            ),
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


class BillableReceiptQuery(ListQuery):
    supplier_id = serializers.UUIDField(required=False)
    line_matching = serializers.BooleanField(required=False)


class BillableReceipts(TenantAPIView):
    @extend_schema(
        operation_id="payables_billable_receipts",
        parameters=[BillableReceiptQuery],
        responses={200: page_schema("BillableReceiptPage", BillableReceiptRead), **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        query = validate(BillableReceiptQuery, request.query_params.dict())
        bills = active_bills(company_id)
        billed = bills.filter(has_matches=False).values("receipt_id")
        available = (
            ReceiptLine.objects.filter(receipt_id=OuterRef("pk"))
            .annotate(
                matched=Coalesce(
                    Sum("payable_matches__quantity", filter=Q(payable_matches__bill__in=bills)),
                    Value(Decimal(0)),
                )
            )
            .filter(quantity__gt=F("matched"))
        )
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
            .filter(Exists(available))
            .select_related("order")
        )
        if supplier_id := query.get("supplier_id"):
            receipts = receipts.filter(order__supplier_id=supplier_id)
        if query.get("line_matching"):
            active_returns = StockDocument.objects.filter(
                company_id=company_id,
                receipt_id=OuterRef("pk"),
                kind="supplier_return",
                reversed_at__isnull=True,
            )
            receipts = receipts.filter(~Exists(active_returns))
        if search := query.get("search"):
            receipts = receipts.filter(
                Q(number__icontains=search)
                | Q(order__number__icontains=search)
                | Q(order__supplier_snapshot__name__icontains=search)
            )
        pager = PageNumberPagination()
        rows = pager.paginate_queryset(receipts.order_by("-created_at", "id"), request)
        return pager.get_paginated_response(BillableReceiptRead(rows, many=True).data)


class AgingAmounts(AgingBuckets):
    supplier_credits = serializers.DecimalField(max_digits=38, decimal_places=4)
    net = serializers.DecimalField(max_digits=38, decimal_places=4)


class SupplierAgingRow(AgingAmounts):
    supplier_id = serializers.UUIDField()
    supplier_code = serializers.CharField()
    supplier_name = serializers.CharField(source="directory_name")


class SupplierAgingRead(serializers.Serializer):
    as_of = serializers.DateField()
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = SupplierAgingRow(many=True)
    totals = AgingAmounts()
    ledger_total = serializers.DecimalField(max_digits=38, decimal_places=4)
    difference = serializers.DecimalField(max_digits=38, decimal_places=4)


def aging_bills(company_id, as_of):
    posted = payable_rows(company_id).filter(journal__entry_date__lte=as_of)
    reversed_ids = posted.filter(reverses__isnull=False).values("reverses_id")
    balance = Case(
        When(kind="bill", then=bill_balance(posted)),
        default=credit_balance(posted),
        output_field=TOTAL,
    )
    return (
        posted.filter(Q(kind="bill") | Q(kind="credit", opening__isnull=False))
        .filter(reverses__isnull=True)
        .exclude(pk__in=reversed_ids)
        .annotate(open_amount=balance)
        .exclude(open_amount=0)
    )


@contextmanager
def supplier_aging_report(user, company_id, raw):
    """Shared by the JSON report and its CSV export so the two cannot drift."""
    authorize(user, company_id)
    as_of = validate(AgingQuery, raw)["as_of"]
    with report_scope(user, company_id) as member, localcontext() as context:
        context.prec = 48
        setup = get_object_or_404(PayableSetup.objects, company_id=company_id)
        ledger = ledger_for(member.company)
        bills = aging_bills(company_id, as_of)
        amounts = aging_buckets(as_of, balance="open_amount", credits="supplier_credits")
        totals = bills.aggregate(**amounts)
        grouped = (
            bills.order_by()
            .values(
                "supplier_id",
                directory_name=F("supplier__name"),
                supplier_code=F("supplier__code"),
            )
            .annotate(**amounts)
            .order_by("supplier_code", "supplier_id")
        )
        control = JournalLine.objects.filter(
            company_id=company_id,
            journal__status="posted",
            journal__entry_date__lte=as_of,
            account_id=setup.payable_account_id,
        ).aggregate(total=Sum(F("credit") - F("debit"), default=0, output_field=TOTAL))["total"]
        meta = {
            "as_of": as_of,
            "currency": ledger.currency,
            "decimal_places": ledger.decimal_places,
            "totals": totals,
            "ledger_total": control,
            "difference": totals["net"] - control,
        }
        yield member, grouped, meta


class SupplierAging(TenantAPIView):
    @extend_schema(
        operation_id="payables_aging",
        parameters=[AgingQuery],
        responses={200: SupplierAgingRead, **ERRORS},
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        with supplier_aging_report(request.user, company_id, raw) as (_, grouped, meta):
            pager = PageNumberPagination()
            page = pager.paginate_queryset(grouped, request)
            return Response(
                SupplierAgingRead(
                    {
                        **meta,
                        "count": pager.page.paginator.count,
                        "next": pager.get_next_link(),
                        "previous": pager.get_previous_link(),
                        "results": page,
                    }
                ).data
            )
