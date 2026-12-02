from contextlib import contextmanager
from decimal import Decimal, localcontext

from django.db.models import Exists, F, OuterRef, Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from foundation.csv_import import ImportIssue, csv_rows, csv_template
from masters.api import ERRORS, page_schema
from sales.models import SalesFulfillment

from .aging import AgingBuckets, AgingQuery, aging_buckets
from .api import MONEY, AccountRead, ListQuery, validate
from .models import JournalLine, ReceivableEntry, ReceivableOpening, ReceivableSetup
from .receivables import (
    DOCUMENT,
    SERVICE_CREDIT_GRANT,
    collect_many,
    configure,
    credit_targets,
    invoice_lines,
    invoice_total,
    post,
    post_return,
    post_service_credit,
    return_options,
    reverse,
    settle_credit,
    with_outstanding,
)
from .receivables_opening import (
    MAX_OPENING_DOCUMENTS,
    OPENING_GRANT,
    import_opening,
    opening_block_reason,
    preview_opening_documents,
)
from .services import ledger_for, report_scope
from .settlements import active
from .valuation import company_day


class ReceivableSetupInput(StrictInput, serializers.Serializer):
    receivable_account_id = serializers.UUIDField()
    revenue_account_id = serializers.UUIDField()
    bank_account_id = serializers.UUIDField()


class ReceivableSetupRead(serializers.ModelSerializer):
    receivable_account = AccountRead(read_only=True)
    revenue_account = AccountRead(read_only=True)
    bank_account = AccountRead(read_only=True)

    class Meta:
        model = ReceivableSetup
        fields = ["id", "receivable_account", "revenue_account", "bank_account"]
        read_only_fields = fields


class ReceivableSetupEnvelope(serializers.Serializer):
    setup = ReceivableSetupRead(allow_null=True)
    posting_date = serializers.DateField()


class ReceivableInvoiceInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    due_date = serializers.DateField()
    note = serializers.CharField(max_length=1000, default="", allow_blank=True)


class ReceivableAmountInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))
    note = serializers.CharField(max_length=1000, default="", allow_blank=True)


class ReceivableCollectionInput(ReceivableAmountInput):
    reference = serializers.CharField(max_length=100)
    bank_account_id = serializers.UUIDField(required=False)


class CollectionAllocationInput(StrictInput, serializers.Serializer):
    invoice_id = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))


class AllocatedCollectionInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    customer_id = serializers.UUIDField()
    reference = serializers.CharField(max_length=100)
    note = serializers.CharField(max_length=1000, default="", allow_blank=True)
    bank_account_id = serializers.UUIDField(required=False)
    allocations = CollectionAllocationInput(many=True, min_length=2, max_length=50)


class ServiceCreditInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    invoice_id = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))
    account_id = serializers.UUIDField()
    note = serializers.CharField(max_length=1000)


class CustomerCreditApplicationInput(ReceivableAmountInput):
    target_id = serializers.UUIDField()


class ReceivableReverseInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    note = serializers.CharField(max_length=1000)


class CustomerReturnLineInput(StrictInput, serializers.Serializer):
    dispatch_line_id = serializers.UUIDField()
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal(".000001")
    )


class CustomerReturnInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    note = serializers.CharField(max_length=1000)
    lines = CustomerReturnLineInput(many=True, min_length=1, max_length=50)


class OpeningDocumentInput(StrictInput, serializers.Serializer):
    """One opening row: an unpaid invoice (due date required) or a customer credit (none)."""

    customer_code = serializers.CharField(max_length=32)
    reference = serializers.CharField(max_length=100)
    kind = serializers.ChoiceField(
        choices=[("invoice", "Unpaid invoice"), ("credit", "Customer credit")], default="invoice"
    )
    document_date = serializers.DateField()
    due_date = serializers.DateField(required=False, allow_null=True)
    amount = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(".0001"))


class ReceivableOpeningInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    reference = serializers.CharField(max_length=100)
    entry_date = serializers.DateField()
    offset_account_id = serializers.UUIDField()
    control_total = serializers.DecimalField(
        max_digits=24, decimal_places=4, min_value=Decimal(".0001")
    )
    documents = OpeningDocumentInput(many=True, min_length=1, max_length=MAX_OPENING_DOCUMENTS)


class CustomerOpeningCsvUpload(StrictInput, serializers.Serializer):
    file = serializers.FileField(max_length=255)


class OpeningPreviewDocument(OpeningDocumentInput):
    amount = serializers.CharField()


class CustomerOpeningCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    documents = OpeningPreviewDocument(many=True)
    invoice_total = serializers.CharField()
    credit_total = serializers.CharField()
    net_total = serializers.CharField()
    issues = ImportIssue(many=True)


def opening_batches(company_id):
    """Opening batches with the invoice and credit sub-totals behind their net control total."""
    posted = Q(documents__reverses__isnull=True)
    return ReceivableOpening.objects.filter(company_id=company_id).annotate(
        invoice_total=Sum(
            "documents__amount",
            filter=posted & Q(documents__kind="invoice"),
            default=0,
            output_field=MONEY,
        ),
        credit_total=Sum(
            "documents__amount",
            filter=posted & Q(documents__kind="credit"),
            default=0,
            output_field=MONEY,
        ),
    )


class ReceivableOpeningRead(serializers.ModelSerializer):
    offset_account = AccountRead(read_only=True)
    invoice_total = serializers.DecimalField(max_digits=38, decimal_places=4, read_only=True)
    credit_total = serializers.DecimalField(max_digits=38, decimal_places=4, read_only=True)

    class Meta:
        model = ReceivableOpening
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


class ReceivableOpeningStatus(serializers.Serializer):
    batch = ReceivableOpeningRead(allow_null=True)
    blocked_reason = serializers.CharField(allow_blank=True)
    posting_date = serializers.DateField()
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()


class ReceivableQuery(ListQuery):
    opening_id = serializers.UUIDField(required=False)
    invoice_id = serializers.UUIDField(required=False)
    open_only = serializers.BooleanField(required=False)
    credit_only = serializers.BooleanField(required=False)


class ReceivableRead(serializers.ModelSerializer):
    entry_date = serializers.DateField(source="journal.entry_date", read_only=True)
    currency = serializers.CharField(source="journal.ledger.currency", read_only=True)
    decimal_places = serializers.IntegerField(
        source="journal.ledger.decimal_places", read_only=True
    )
    customer_name = serializers.CharField(source="party_name", read_only=True)
    fulfillment_number = serializers.CharField(
        source="fulfillment.number", read_only=True, allow_null=True
    )
    order_id = serializers.UUIDField(source="fulfillment.order_id", read_only=True, allow_null=True)
    order_number = serializers.CharField(
        source="fulfillment.order.number", read_only=True, allow_null=True
    )
    opening_id = serializers.UUIDField(read_only=True, allow_null=True)
    invoice_id = serializers.UUIDField(read_only=True, allow_null=True)
    target_invoice_id = serializers.UUIDField(read_only=True, allow_null=True)
    bank_account = AccountRead(read_only=True, allow_null=True)
    bank_account_id = serializers.UUIDField(read_only=True, allow_null=True)
    service_account = AccountRead(read_only=True, allow_null=True)
    service_account_id = serializers.UUIDField(read_only=True, allow_null=True)
    journal_id = serializers.UUIDField(read_only=True)
    reverses_id = serializers.UUIDField(read_only=True, allow_null=True)
    reversal_id = serializers.UUIDField(source="reversal.pk", read_only=True, allow_null=True)
    outstanding = serializers.DecimalField(
        max_digits=38, decimal_places=4, read_only=True, allow_null=True
    )

    class Meta:
        model = ReceivableEntry
        fields = [
            "id",
            "kind",
            "reference",
            "customer_name",
            "fulfillment_number",
            "order_id",
            "order_number",
            "opening_id",
            "entry_date",
            "document_date",
            "due_date",
            "invoice_id",
            "target_invoice_id",
            "bank_account",
            "bank_account_id",
            "service_account",
            "service_account_id",
            "journal_id",
            "currency",
            "decimal_places",
            "amount",
            "outstanding",
            "note",
            "reverses_id",
            "reversal_id",
            "allocation_token",
        ]
        read_only_fields = fields


class AllocatedCollectionRead(serializers.Serializer):
    results = ReceivableRead(many=True)
    total = serializers.DecimalField(max_digits=38, decimal_places=4)


class InvoiceFulfillmentRead(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="order.customer_snapshot.name", read_only=True)
    order_number = serializers.CharField(source="order.number", read_only=True)

    class Meta:
        model = SalesFulfillment
        fields = ["id", "number", "customer_name", "order_number"]
        read_only_fields = fields


class InvoiceFulfillmentLine(serializers.Serializer):
    item = serializers.CharField()
    unit = serializers.CharField()
    quantity = serializers.DecimalField(max_digits=18, decimal_places=6)
    unit_price = serializers.DecimalField(max_digits=16, decimal_places=4)
    amount = serializers.DecimalField(max_digits=24, decimal_places=4)


class CustomerReturnLineRead(serializers.Serializer):
    item = serializers.CharField(source="snapshot.item_code")
    unit = serializers.CharField(source="snapshot.unit_code")
    quantity = serializers.DecimalField(max_digits=18, decimal_places=6)


class CustomerReturnOption(serializers.Serializer):
    id = serializers.UUIDField()
    item = serializers.CharField()
    unit = serializers.CharField()
    quantity = serializers.DecimalField(max_digits=18, decimal_places=6)
    returnable = serializers.DecimalField(max_digits=18, decimal_places=6)


class CustomerReturnSource(serializers.Serializer):
    warehouse = serializers.CharField()
    lines = CustomerReturnOption(many=True)


class ReceivableDetailRead(ReceivableRead):
    customer_address = serializers.CharField(
        source="party_address", read_only=True, allow_blank=True
    )
    lines = InvoiceFulfillmentLine(many=True, read_only=True)
    stock_return_id = serializers.UUIDField(read_only=True, allow_null=True)
    stock_return_number = serializers.CharField(
        source="stock_return.number", read_only=True, allow_null=True
    )
    returned_lines = CustomerReturnLineRead(
        source="stock_return.entries", many=True, read_only=True, default=[]
    )
    has_dispatch = serializers.BooleanField(read_only=True)

    class Meta(ReceivableRead.Meta):
        fields = [
            *ReceivableRead.Meta.fields,
            "customer_address",
            "lines",
            "stock_return_id",
            "stock_return_number",
            "returned_lines",
            "has_dispatch",
        ]
        read_only_fields = fields


class InvoicePreviewRead(serializers.Serializer):
    source = InvoiceFulfillmentRead()
    invoice_id = serializers.UUIDField(allow_null=True)
    lines = InvoiceFulfillmentLine(many=True)
    amount = serializers.DecimalField(max_digits=24, decimal_places=4)
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()


class ReceivableSummaryRead(serializers.Serializer):
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    total = serializers.DecimalField(max_digits=38, decimal_places=4)
    overdue = serializers.DecimalField(max_digits=38, decimal_places=4)
    customer_credits = serializers.DecimalField(max_digits=38, decimal_places=4)
    ledger_total = serializers.DecimalField(max_digits=38, decimal_places=4)
    difference = serializers.DecimalField(max_digits=38, decimal_places=4)


class CustomerAgingAmounts(AgingBuckets):
    customer_credits = serializers.DecimalField(max_digits=38, decimal_places=4)
    net = serializers.DecimalField(max_digits=38, decimal_places=4)


class CustomerAgingRow(CustomerAgingAmounts):
    customer_id = serializers.UUIDField(source="party_id")
    customer_code = serializers.CharField(source="party_code")
    customer_name = serializers.CharField(source="party_name")


class CustomerAgingRead(serializers.Serializer):
    as_of = serializers.DateField()
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = CustomerAgingRow(many=True)
    totals = CustomerAgingAmounts()
    ledger_total = serializers.DecimalField(max_digits=38, decimal_places=4)
    difference = serializers.DecimalField(max_digits=38, decimal_places=4)


def authorize(actor, company_id):
    require_permission(actor, company_id, "finance.read")
    return require_permission(actor, company_id, "receivables.read").company


def setup_rows(company_id):
    return ReceivableSetup.objects.filter(company_id=company_id).select_related(
        "receivable_account", "revenue_account", "bank_account"
    )


def entry_rows(company_id):
    return with_outstanding(
        ReceivableEntry.objects.filter(
            company_id=company_id, journal__status="posted"
        ).select_related(
            "reversal",
            "journal__ledger",
            "fulfillment__order",
            "customer",
            "bank_account",
            "service_account",
        )
    )


def billable(company_id):
    invoices = active(ReceivableEntry.objects.filter(kind="invoice", fulfillment_id=OuterRef("id")))
    return (
        SalesFulfillment.objects.filter(
            company_id=company_id, status=SalesFulfillment.Status.POSTED
        )
        .select_related("order")
        .filter(~Exists(invoices))
    )


def respond(company_id, row, created):
    row = entry_rows(company_id).get(pk=row.pk)
    return Response(ReceivableRead(row).data, status=201 if created else 200)


class ReceivableSetupView(TenantAPIView):
    @extend_schema(
        operation_id="receivable_setup_read", responses={200: ReceivableSetupEnvelope, **ERRORS}
    )
    def get(self, request, company_id):
        company = authorize(request.user, company_id)
        return Response(
            ReceivableSetupEnvelope(
                {
                    "setup": setup_rows(company_id).first(),
                    "posting_date": company_day(company),
                }
            ).data
        )

    @extend_schema(
        operation_id="receivable_setup_configure",
        request=ReceivableSetupInput,
        responses={201: ReceivableSetupRead, 200: ReceivableSetupRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, "finance.configure")
        row, created = configure(
            request.user, company_id, validate(ReceivableSetupInput, request.data)
        )
        return Response(ReceivableSetupRead(row).data, status=201 if created else 200)


def receivable_list_rows(company_id, values):
    """Shared by the JSON list and its CSV export so the two cannot drift."""
    rows = entry_rows(company_id)
    if opening_id := values.get("opening_id"):
        rows = rows.filter(opening_id=opening_id)
    if invoice_id := values.get("invoice_id"):
        rows = rows.filter(Q(invoice_id=invoice_id) | Q(target_invoice_id=invoice_id))
    if values.get("open_only"):
        rows = rows.filter(outstanding__gt=0)
    if values.get("credit_only"):
        rows = rows.filter(outstanding__lt=0)
    if search := values.get("search"):
        rows = rows.filter(
            Q(reference__icontains=search)
            | Q(fulfillment__number__icontains=search)
            | Q(customer_name__icontains=search)
            | Q(fulfillment__order__customer_snapshot__name__icontains=search)
        )
    return rows


class ReceivableList(TenantAPIView):
    @extend_schema(
        operation_id="receivable_list",
        parameters=[ReceivableQuery],
        responses={200: page_schema("ReceivablePage", ReceivableRead), **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        values = validate(ReceivableQuery, request.query_params.dict())
        rows = receivable_list_rows(company_id, values)
        pager = PageNumberPagination()
        page = pager.paginate_queryset(rows, request)
        return pager.get_paginated_response(ReceivableRead(page, many=True).data)


class ReceivableOpeningView(TenantAPIView):
    @extend_schema(
        operation_id="receivables_opening_status",
        responses={200: ReceivableOpeningStatus, **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        with report_scope(request.user, company_id) as member:
            setup = get_object_or_404(ReceivableSetup.objects, company_id=company_id)
            ledger = ledger_for(member.company)
            batch = opening_batches(company_id).select_related("offset_account").first()
            status = {
                "batch": batch,
                "blocked_reason": opening_block_reason(setup) if not batch else "",
                "posting_date": company_day(member.company),
                "currency": ledger.currency,
                "decimal_places": ledger.decimal_places,
            }
            return Response(ReceivableOpeningStatus(status).data)

    @extend_schema(
        operation_id="receivables_opening_import",
        request=ReceivableOpeningInput,
        responses={200: ReceivableOpeningRead, 201: ReceivableOpeningRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        row, created = import_opening(
            request.user, company_id, **validate(ReceivableOpeningInput, request.data)
        )
        row = opening_batches(company_id).select_related("offset_account").get(pk=row.pk)
        return Response(ReceivableOpeningRead(row).data, status=201 if created else 200)


class ReceivableOpeningCsvView(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="receivables_opening_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, OPENING_GRANT)
        return csv_template(OpeningDocumentInput, "tessuvra-customer-opening-template.csv")

    @extend_schema(
        operation_id="receivables_opening_csv_preview",
        request=CustomerOpeningCsvUpload,
        responses={200: CustomerOpeningCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, OPENING_GRANT)
        upload = validate(CustomerOpeningCsvUpload, request.data)
        count, rows, issues = csv_rows(
            upload["file"], OpeningDocumentInput, max_rows=MAX_OPENING_DOCUMENTS
        )
        with report_scope(request.user, company_id) as member:
            require_permission(request.user, company_id, OPENING_GRANT)
            documents, totals, document_issues = preview_opening_documents(member.company, rows)
        issues.extend(document_issues)
        result = {
            "rows": count,
            "documents": [] if issues else documents,
            **totals,
            "issues": sorted(issues, key=lambda issue: issue["line"]),
        }
        return Response(CustomerOpeningCsvPreview(result).data)


class ReceivableDetail(TenantAPIView):
    @extend_schema(operation_id="receivable_read", responses={200: ReceivableDetailRead, **ERRORS})
    def get(self, request, company_id, record_id):
        authorize(request.user, company_id)
        row = get_object_or_404(
            entry_rows(company_id)
            .select_related("stock_return")
            .prefetch_related("stock_return__entries"),
            pk=record_id,
        )
        row.has_dispatch = (
            row.fulfillment_id is not None and row.fulfillment.stock_document_id is not None
        )
        row.lines = (
            invoice_lines(row.fulfillment, row.journal.ledger.decimal_places)
            if row.kind == ReceivableEntry.Kind.INVOICE and row.fulfillment_id
            else []
        )
        return Response(ReceivableDetailRead(row).data)


class BillableFulfillments(TenantAPIView):
    @extend_schema(
        operation_id="receivable_billable_fulfillments",
        parameters=[ListQuery],
        responses={200: page_schema("InvoiceFulfillmentPage", InvoiceFulfillmentRead), **ERRORS},
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        query = validate(ListQuery, request.query_params.dict())
        rows = billable(company_id)
        if search := query.get("search"):
            rows = rows.filter(
                Q(number__icontains=search)
                | Q(order__number__icontains=search)
                | Q(order__customer_snapshot__name__icontains=search)
            )
        pager = PageNumberPagination()
        page = pager.paginate_queryset(rows, request)
        return pager.get_paginated_response(InvoiceFulfillmentRead(page, many=True).data)


class ReceivableInvoice(TenantAPIView):
    @extend_schema(
        operation_id="receivable_invoice_preview", responses={200: InvoicePreviewRead, **ERRORS}
    )
    def get(self, request, company_id, record_id):
        company = authorize(request.user, company_id)
        row = get_object_or_404(
            SalesFulfillment.objects.select_related("order"),
            company=company,
            pk=record_id,
            status=SalesFulfillment.Status.POSTED,
        )
        existing = active(
            ReceivableEntry.objects.filter(company=company, fulfillment=row, kind="invoice")
        ).first()
        ledger = ledger_for(company)
        lines = invoice_lines(row, ledger.decimal_places)
        return Response(
            InvoicePreviewRead(
                {
                    "source": row,
                    "invoice_id": existing.pk if existing else None,
                    "lines": lines,
                    "amount": invoice_total(lines, ledger.decimal_places),
                    "currency": ledger.currency,
                    "decimal_places": ledger.decimal_places,
                }
            ).data
        )

    @extend_schema(
        operation_id="receivable_invoice_post",
        request=ReceivableInvoiceInput,
        responses={201: ReceivableRead, 200: ReceivableRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, "receivables.invoice")
        row, created = post(
            request.user,
            company_id,
            "invoice",
            record_id,
            **validate(ReceivableInvoiceInput, request.data),
        )
        return respond(company_id, row, created)


class ReceivableCollection(TenantAPIView):
    @extend_schema(
        operation_id="receivable_collection_post",
        request=ReceivableCollectionInput,
        responses={201: ReceivableRead, 200: ReceivableRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, "receivables.collect")
        row, created = post(
            request.user,
            company_id,
            "collection",
            record_id,
            **validate(ReceivableCollectionInput, request.data),
        )
        return respond(company_id, row, created)


class AllocatedCollection(TenantAPIView):
    @extend_schema(
        operation_id="receivables_collection_allocate",
        request=AllocatedCollectionInput,
        responses={201: AllocatedCollectionRead, 200: AllocatedCollectionRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, "receivables.collect")
        rows, created = collect_many(
            request.user, company_id, **validate(AllocatedCollectionInput, request.data)
        )
        found = entry_rows(company_id).filter(pk__in=[row.pk for row in rows])
        by_id = {row.pk: row for row in found}
        ordered = [by_id[row.pk] for row in rows]
        total = sum((row.amount for row in ordered), Decimal(0))
        data = AllocatedCollectionRead({"results": ordered, "total": total}).data
        return Response(data, status=201 if created else 200)


class CustomerRefund(TenantAPIView):
    @extend_schema(
        operation_id="receivable_refund_post",
        request=ReceivableCollectionInput,
        responses={201: ReceivableRead, 200: ReceivableRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        authorize(request.user, company_id)
        row, created = settle_credit(
            request.user,
            company_id,
            "refund",
            record_id,
            **validate(ReceivableCollectionInput, request.data),
        )
        return respond(company_id, row, created)


class ServiceCredit(TenantAPIView):
    @extend_schema(
        operation_id="receivables_service_credit",
        request=ServiceCreditInput,
        responses={201: ReceivableRead, 200: ReceivableRead, **ERRORS},
    )
    def post(self, request, company_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, SERVICE_CREDIT_GRANT)
        values = validate(ServiceCreditInput, request.data)
        row, created = post_service_credit(
            request.user,
            company_id,
            values.pop("invoice_id"),
            values.pop("client_token"),
            **values,
        )
        return respond(company_id, row, created)


class CustomerCreditApplication(TenantAPIView):
    @extend_schema(
        operation_id="receivable_credit_targets",
        parameters=[ListQuery],
        responses={200: page_schema("CreditTargetPage", ReceivableRead), **ERRORS},
    )
    def get(self, request, company_id, record_id):
        authorize(request.user, company_id)
        query = validate(ListQuery, request.query_params.dict())
        documents = active(entry_rows(company_id)).filter(DOCUMENT)
        source = get_object_or_404(documents, pk=record_id)
        targets = credit_targets(documents, source).filter(outstanding__gt=0)
        if search := query.get("search"):
            targets = targets.filter(reference__icontains=search)
        pager = PageNumberPagination()
        page = pager.paginate_queryset(targets, request)
        return pager.get_paginated_response(ReceivableRead(page, many=True).data)

    @extend_schema(
        operation_id="receivable_credit_apply",
        request=CustomerCreditApplicationInput,
        responses={201: ReceivableRead, 200: ReceivableRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        authorize(request.user, company_id)
        row, created = settle_credit(
            request.user,
            company_id,
            "apply_credit",
            record_id,
            **validate(CustomerCreditApplicationInput, request.data),
        )
        return respond(company_id, row, created)


class ReceivableReverse(TenantAPIView):
    @extend_schema(
        operation_id="receivable_reverse",
        request=ReceivableReverseInput,
        responses={201: ReceivableRead, 200: ReceivableRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, "receivables.reverse")
        row, created = reverse(
            request.user, company_id, record_id, **validate(ReceivableReverseInput, request.data)
        )
        return respond(company_id, row, created)


class CustomerReturn(TenantAPIView):
    @extend_schema(
        operation_id="receivable_return_source", responses={200: CustomerReturnSource, **ERRORS}
    )
    def get(self, request, company_id, record_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, "inventory.read")
        invoice = get_object_or_404(
            active(entry_rows(company_id))
            .filter(kind="invoice")
            .select_related("fulfillment__stock_document", "fulfillment__warehouse"),
            pk=record_id,
        )
        lines = return_options(invoice)
        return Response(
            CustomerReturnSource(
                {
                    "warehouse": invoice.fulfillment.warehouse.code,
                    "lines": lines,
                }
            ).data
        )

    @extend_schema(
        operation_id="receivable_return_post",
        request=CustomerReturnInput,
        responses={201: ReceivableRead, 200: ReceivableRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        authorize(request.user, company_id)
        require_permission(request.user, company_id, "receivables.return")
        row, created = post_return(
            request.user, company_id, record_id, **validate(CustomerReturnInput, request.data)
        )
        return respond(company_id, row, created)


class ReceivableSummary(TenantAPIView):
    @extend_schema(
        operation_id="receivable_reconciliation", responses={200: ReceivableSummaryRead, **ERRORS}
    )
    def get(self, request, company_id):
        authorize(request.user, company_id)
        with report_scope(request.user, company_id) as member, localcontext() as context:
            context.prec = 48
            setup = get_object_or_404(ReceivableSetup.objects, company_id=company_id)
            ledger = ledger_for(member.company)
            totals = (
                entry_rows(company_id)
                .filter(DOCUMENT)
                .aggregate(
                    total=Sum("outstanding", default=0, output_field=MONEY),
                    overdue=Sum(
                        "outstanding",
                        filter=Q(due_date__lt=company_day(member.company), outstanding__gt=0),
                        default=0,
                        output_field=MONEY,
                    ),
                    customer_credits=Sum(
                        -F("outstanding"),
                        filter=Q(outstanding__lt=0),
                        default=0,
                        output_field=MONEY,
                    ),
                )
            )
            ledger_total = JournalLine.objects.filter(
                company_id=company_id,
                journal__status="posted",
                account_id=setup.receivable_account_id,
            ).aggregate(total=Sum(F("debit") - F("credit"), default=0, output_field=MONEY))["total"]
            return Response(
                ReceivableSummaryRead(
                    {
                        "currency": ledger.currency,
                        "decimal_places": ledger.decimal_places,
                        **totals,
                        "ledger_total": ledger_total,
                        "difference": totals["total"] - ledger_total,
                    }
                ).data
            )


@contextmanager
def customer_aging_report(user, company_id, raw):
    """Shared by the JSON report and its CSV export so the two cannot drift."""
    authorize(user, company_id)
    as_of = validate(AgingQuery, raw)["as_of"]
    with report_scope(user, company_id) as member, localcontext() as context:
        context.prec = 48
        setup = get_object_or_404(ReceivableSetup.objects, company_id=company_id)
        ledger = ledger_for(member.company)
        invoices = with_outstanding(
            ReceivableEntry.objects.filter(
                company_id=company_id,
                journal__status="posted",
                journal__entry_date__lte=as_of,
            ).filter(DOCUMENT),
            as_of=as_of,
        ).filter(Q(outstanding__gt=0) | Q(outstanding__lt=0))
        amounts = aging_buckets(as_of, balance="outstanding", credits="customer_credits")
        totals = invoices.aggregate(**amounts)
        grouped = (
            invoices.order_by()
            .values(
                party_id=Coalesce("customer_id", "fulfillment__order__customer_id"),
                party_code=Coalesce("customer__code", "fulfillment__order__customer__code"),
                party_name=Coalesce("customer__name", "fulfillment__order__customer__name"),
            )
            .annotate(**amounts)
            .order_by("party_code", "party_id")
        )
        control = JournalLine.objects.filter(
            company_id=company_id,
            journal__status="posted",
            journal__entry_date__lte=as_of,
            account_id=setup.receivable_account_id,
        ).aggregate(total=Sum(F("debit") - F("credit"), default=0, output_field=MONEY))["total"]
        meta = {
            "as_of": as_of,
            "currency": ledger.currency,
            "decimal_places": ledger.decimal_places,
            "totals": totals,
            "ledger_total": control,
            "difference": totals["net"] - control,
        }
        yield member, grouped, meta


class CustomerAging(TenantAPIView):
    @extend_schema(
        operation_id="receivables_aging",
        parameters=[AgingQuery],
        responses={200: CustomerAgingRead, **ERRORS},
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        with customer_aging_report(request.user, company_id, raw) as (_, grouped, meta):
            pager = PageNumberPagination()
            page = pager.paginate_queryset(grouped, request)
            return Response(
                CustomerAgingRead(
                    {
                        **meta,
                        "count": pager.page.paginator.count,
                        "next": pager.get_next_link(),
                        "previous": pager.get_previous_link(),
                        "results": page,
                    }
                ).data
            )
