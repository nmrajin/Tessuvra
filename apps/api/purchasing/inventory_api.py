from decimal import Decimal

from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from foundation.csv_import import ImportIssue, csv_rows, csv_template
from masters.api import ERRORS, page_schema
from masters.models import Item

from .api import CancelInput, ItemSnapshot
from .fulfillment_api import ListQuery, inputs, paginate, params
from .inventory import GRANTS, post_document, returned_quantities, reverse_document
from .inventory_import import import_stock_sheet, preview_rows
from .models import GoodsReceipt, StockDocument, StockDocumentLine, Warehouse
from .stock_corrections import (
    MAX_OPENING_IMPORT,
    bucket_movements,
    import_count_sheet,
    import_opening_stock,
    movement_snapshot,
    opening_allowed,
    post_correction,
    preview_count_rows,
    preview_opening_rows,
    valuation_setup,
)


class StockLineInput(StrictInput, serializers.Serializer):
    item_id = serializers.UUIDField(required=False)
    receipt_line_id = serializers.UUIDField(required=False)
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal(".000001")
    )


class StockDocumentInput(StrictInput, serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=[
            choice
            for choice in StockDocument.Kind.choices
            if choice[0] in ("transfer", "issue", "supplier_return")
        ]
    )
    client_token = serializers.UUIDField()
    source_warehouse_id = serializers.UUIDField(allow_null=True, default=None)
    destination_warehouse_id = serializers.UUIDField(allow_null=True, default=None)
    receipt_id = serializers.UUIDField(allow_null=True, default=None)
    receipt_version = serializers.IntegerField(min_value=1, allow_null=True, default=None)
    lines = StockLineInput(many=True, min_length=1, max_length=50)
    reason = serializers.CharField(max_length=1000)
    reference = serializers.CharField(max_length=160, allow_blank=True, default="")


class StockDocumentQuery(ListQuery):
    kind = serializers.ChoiceField(choices=StockDocument.Kind.choices, required=False)
    receipt_id = serializers.UUIDField(required=False)


class StockDocumentSummary(serializers.ModelSerializer):
    receipt_id = serializers.UUIDField(read_only=True, allow_null=True)
    receipt_number = serializers.CharField(source="receipt.number", read_only=True, allow_null=True)
    created_by = serializers.EmailField(source="created_by.email", read_only=True)

    class Meta:
        model = StockDocument
        fields = [
            "id",
            "kind",
            "number",
            "reason",
            "reference",
            "receipt_id",
            "receipt_number",
            "version",
            "created_by",
            "created_at",
            "reversed_at",
        ]
        read_only_fields = fields


class StockEntryRead(serializers.ModelSerializer):
    warehouse_id = serializers.UUIDField(read_only=True)
    warehouse_code = serializers.CharField(source="warehouse.code", read_only=True)
    snapshot = ItemSnapshot(read_only=True)

    class Meta:
        model = StockDocumentLine
        fields = [
            "id",
            "position",
            "direction",
            "warehouse_id",
            "warehouse_code",
            "snapshot",
            "quantity",
            "on_hand_before",
            "counted_quantity",
        ]
        read_only_fields = fields


class StockDocumentRead(StockDocumentSummary):
    entries = StockEntryRead(many=True, read_only=True)
    reversed_by = serializers.EmailField(
        source="reversed_by.email", read_only=True, allow_null=True
    )

    class Meta(StockDocumentSummary.Meta):
        fields = [*StockDocumentSummary.Meta.fields, "entries", "reversed_by", "reversal_reason"]
        read_only_fields = fields


class ReturnLineRead(serializers.Serializer):
    id = serializers.UUIDField()
    item_code = serializers.CharField()
    item_name = serializers.CharField()
    unit_code = serializers.CharField()
    quantity = serializers.DecimalField(max_digits=18, decimal_places=6)
    returned_quantity = serializers.DecimalField(max_digits=18, decimal_places=6)
    returnable_quantity = serializers.DecimalField(max_digits=18, decimal_places=6)


class ReturnSourceRead(serializers.Serializer):
    id = serializers.UUIDField()
    number = serializers.CharField()
    version = serializers.IntegerField()
    order_id = serializers.UUIDField()
    warehouse_code = serializers.CharField(allow_null=True)
    reversed_at = serializers.DateTimeField(allow_null=True)
    lines = ReturnLineRead(many=True)


def documents(company_id):
    return StockDocument.objects.filter(company_id=company_id).select_related(
        "receipt", "created_by", "reversed_by"
    )


class StockDocumentList(TenantAPIView):
    @extend_schema(
        operation_id="stock_documents_list",
        parameters=[StockDocumentQuery],
        responses={200: page_schema("StockDocumentPage", StockDocumentSummary), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "inventory.read")
        query = params(StockDocumentQuery, request)
        rows = documents(company_id)
        for key in ["kind", "receipt_id"]:
            if key in query:
                rows = rows.filter(**{key: query[key]})
        if search := query.get("search"):
            rows = rows.filter(
                Q(number__icontains=search)
                | Q(reference__icontains=search)
                | Q(reason__icontains=search)
            )
        return paginate(request, rows, StockDocumentSummary)

    @extend_schema(
        operation_id="stock_documents_post",
        request=StockDocumentInput,
        responses={201: StockDocumentRead, 200: StockDocumentRead, **ERRORS},
    )
    def post(self, request, company_id):
        # Authorize scope before validating user-supplied document content.
        require_permission(request.user, company_id, "inventory.read")
        row, created = post_document(
            request.user, company_id, **inputs(StockDocumentInput, request)
        )
        row = documents(company_id).prefetch_related("entries__warehouse").get(pk=row.pk)
        return Response(StockDocumentRead(row).data, status=201 if created else 200)


class CorrectionBucketQuery(StrictInput, serializers.Serializer):
    warehouse_id = serializers.UUIDField()
    item_id = serializers.UUIDField()


class CorrectionBucketRead(serializers.Serializer):
    last_movement_id = serializers.UUIDField(allow_null=True)
    on_hand = serializers.DecimalField(max_digits=38, decimal_places=6)
    opening_allowed = serializers.BooleanField()
    currency = serializers.CharField(allow_null=True)
    decimal_places = serializers.IntegerField(allow_null=True)


class CorrectionLineInput(StrictInput, serializers.Serializer):
    item_id = serializers.UUIDField()
    expected_movement_id = serializers.UUIDField(allow_null=True)
    counted_quantity = serializers.DecimalField(
        max_digits=38, decimal_places=6, min_value=Decimal(0)
    )
    entered_value = serializers.DecimalField(
        max_digits=24, decimal_places=4, min_value=Decimal(0), default=None, allow_null=True
    )


class StockCorrectionInput(StrictInput, serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=[
            (StockDocument.Kind.OPENING, "Opening stock"),
            (StockDocument.Kind.COUNT, "Stock count adjustment"),
        ]
    )
    warehouse_id = serializers.UUIDField()
    offset_account_id = serializers.UUIDField(default=None, allow_null=True)
    client_token = serializers.UUIDField()
    reason = serializers.CharField(max_length=1000)
    reference = serializers.CharField(max_length=160, allow_blank=True, default="")
    lines = CorrectionLineInput(many=True, min_length=1, max_length=50)


class StockCorrections(TenantAPIView):
    @extend_schema(
        operation_id="stock_correction_bucket",
        parameters=[CorrectionBucketQuery],
        responses={200: CorrectionBucketRead, **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "inventory.read")
        require_permission(request.user, company_id, "catalog.read")
        query = params(CorrectionBucketQuery, request)
        warehouse = get_object_or_404(
            Warehouse.objects, company_id=company_id, pk=query["warehouse_id"], is_active=True
        )
        item = get_object_or_404(
            Item.objects, company_id=company_id, pk=query["item_id"], kind="stock", is_active=True
        )
        movements = bucket_movements(company_id, warehouse.pk, item.pk)
        last, on_hand = movement_snapshot(movements)
        setup = valuation_setup(company_id)
        return Response(
            CorrectionBucketRead(
                {
                    "last_movement_id": last,
                    "on_hand": on_hand,
                    "opening_allowed": on_hand == 0 and opening_allowed(movements),
                    "currency": setup.ledger.currency if setup else None,
                    "decimal_places": setup.ledger.decimal_places if setup else None,
                }
            ).data
        )

    @extend_schema(
        operation_id="stock_correction_post",
        request=StockCorrectionInput,
        responses={201: StockDocumentRead, 200: StockDocumentRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "inventory.read")
        row, created = post_correction(
            request.user, company_id, **inputs(StockCorrectionInput, request)
        )
        row = documents(company_id).prefetch_related("entries__warehouse").get(pk=row.pk)
        return Response(StockDocumentRead(row).data, status=201 if created else 200)


class OpeningStockRowInput(StrictInput, serializers.Serializer):
    warehouse_code = serializers.CharField(max_length=32)
    item_code = serializers.CharField(max_length=32)
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal(".000001")
    )
    value = serializers.DecimalField(
        max_digits=24, decimal_places=4, min_value=Decimal(0), required=False, allow_null=True
    )


class OpeningStockImportInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    equity_account_id = serializers.UUIDField(default=None, allow_null=True)
    rows = OpeningStockRowInput(many=True, min_length=1, max_length=MAX_OPENING_IMPORT)


class OpeningStockCsvUpload(StrictInput, serializers.Serializer):
    file = serializers.FileField(max_length=255)


class OpeningStockPreviewRow(serializers.Serializer):
    line = serializers.IntegerField()
    warehouse_code = serializers.CharField()
    item_code = serializers.CharField()
    quantity = serializers.CharField(allow_null=True)
    value = serializers.CharField(allow_null=True)
    errors = serializers.ListField(child=serializers.CharField())


class OpeningStockCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    valid = serializers.BooleanField()
    valuation_active = serializers.BooleanField()
    currency = serializers.CharField(allow_null=True)
    decimal_places = serializers.IntegerField(allow_null=True)
    lines = OpeningStockPreviewRow(many=True)
    issues = ImportIssue(many=True)


class OpeningStockImportRead(serializers.Serializer):
    import_token = serializers.UUIDField()
    count = serializers.IntegerField()
    documents = StockDocumentRead(many=True)


class OpeningStockCsv(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="stock_opening_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "inventory.opening")
        return csv_template(OpeningStockRowInput, "tessuvra-opening-stock-template.csv")

    @extend_schema(
        operation_id="stock_opening_csv_preview",
        request=OpeningStockCsvUpload,
        responses={200: OpeningStockCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "inventory.opening")
        upload = inputs(OpeningStockCsvUpload, request)
        count, rows, issues = csv_rows(
            upload["file"], OpeningStockRowInput, max_rows=MAX_OPENING_IMPORT
        )
        lines, setup = preview_opening_rows(request.user, company_id, rows)
        issues.extend(
            {"line": line["line"], "message": message}
            for line in lines
            for message in line["errors"]
        )
        result = {
            "rows": count,
            "valid": not issues,
            "valuation_active": setup is not None,
            "currency": setup.ledger.currency if setup else None,
            "decimal_places": setup.ledger.decimal_places if setup else None,
            "lines": lines,
            "issues": sorted(issues, key=lambda issue: issue["line"]),
        }
        return Response(OpeningStockCsvPreview(result).data)


class OpeningStockImport(TenantAPIView):
    @extend_schema(
        operation_id="stock_opening_import",
        request=OpeningStockImportInput,
        responses={201: OpeningStockImportRead, 200: OpeningStockImportRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "inventory.read")
        data = inputs(OpeningStockImportInput, request)
        posted, created = import_opening_stock(
            request.user,
            company_id,
            data["client_token"],
            data["rows"],
            data["equity_account_id"],
        )
        rows = documents(company_id).prefetch_related("entries__warehouse")
        rows = rows.filter(pk__in=[row.pk for row in posted]).order_by("number")
        return Response(
            OpeningStockImportRead(
                {
                    "import_token": data["client_token"],
                    "count": len(posted),
                    "documents": rows,
                }
            ).data,
            status=201 if created else 200,
        )


class CountSheetRowInput(StrictInput, serializers.Serializer):
    warehouse_code = serializers.CharField(max_length=32)
    item_code = serializers.CharField(max_length=32)
    counted_quantity = serializers.DecimalField(
        max_digits=38, decimal_places=6, min_value=Decimal(0)
    )
    value = serializers.DecimalField(
        max_digits=24, decimal_places=4, min_value=Decimal(0), required=False, allow_null=True
    )


class CountImportRowInput(CountSheetRowInput):
    expected_movement_id = serializers.UUIDField(allow_null=True)


class CountImportInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    reason = serializers.CharField(max_length=1000)
    rows = CountImportRowInput(many=True, min_length=1, max_length=MAX_OPENING_IMPORT)


class CountSheetPreviewRow(serializers.Serializer):
    line = serializers.IntegerField()
    warehouse_code = serializers.CharField()
    item_code = serializers.CharField()
    on_hand = serializers.CharField(allow_null=True)
    reserved = serializers.CharField(allow_null=True)
    counted = serializers.CharField(allow_null=True)
    difference = serializers.CharField(allow_null=True)
    no_change = serializers.BooleanField()
    value_required = serializers.BooleanField()
    value = serializers.CharField(allow_null=True)
    last_movement_id = serializers.UUIDField(allow_null=True)
    errors = serializers.ListField(child=serializers.CharField())


class CountSheetCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    valid = serializers.BooleanField()
    changes = serializers.IntegerField()
    unchanged = serializers.IntegerField()
    valuation_active = serializers.BooleanField()
    currency = serializers.CharField(allow_null=True)
    decimal_places = serializers.IntegerField(allow_null=True)
    lines = CountSheetPreviewRow(many=True)
    issues = ImportIssue(many=True)


class CountImportRead(serializers.Serializer):
    import_token = serializers.UUIDField()
    count = serializers.IntegerField()
    rows_posted = serializers.IntegerField()
    rows_skipped = serializers.IntegerField()
    documents = StockDocumentRead(many=True)


class CountSheetCsv(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="stock_count_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "inventory.count")
        return csv_template(CountSheetRowInput, "tessuvra-stock-count-template.csv")

    @extend_schema(
        operation_id="stock_count_csv_preview",
        request=OpeningStockCsvUpload,
        responses={200: CountSheetCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "inventory.count")
        upload = inputs(OpeningStockCsvUpload, request)
        count, rows, issues = csv_rows(
            upload["file"], CountSheetRowInput, max_rows=MAX_OPENING_IMPORT
        )
        lines, setup = preview_count_rows(request.user, company_id, rows)
        issues.extend(
            {"line": line["line"], "message": message}
            for line in lines
            for message in line["errors"]
        )
        result = {
            "rows": count,
            "valid": not issues,
            "changes": sum(
                1
                for line in lines
                if line["difference"] and not line["no_change"] and not line["errors"]
            ),
            "unchanged": sum(1 for line in lines if line["no_change"] and not line["errors"]),
            "valuation_active": setup is not None,
            "currency": setup.ledger.currency if setup else None,
            "decimal_places": setup.ledger.decimal_places if setup else None,
            "lines": lines,
            "issues": sorted(issues, key=lambda issue: issue["line"]),
        }
        return Response(CountSheetCsvPreview(result).data)


class CountSheetImport(TenantAPIView):
    @extend_schema(
        operation_id="stock_count_import",
        request=CountImportInput,
        responses={201: CountImportRead, 200: CountImportRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "inventory.read")
        data = inputs(CountImportInput, request)
        posted, created, rows_posted, rows_skipped = import_count_sheet(
            request.user, company_id, data["client_token"], data["reason"], data["rows"]
        )
        rows = documents(company_id).prefetch_related("entries__warehouse")
        rows = rows.filter(pk__in=[row.pk for row in posted]).order_by("number")
        return Response(
            CountImportRead(
                {
                    "import_token": data["client_token"],
                    "count": len(posted),
                    "rows_posted": rows_posted,
                    "rows_skipped": rows_skipped,
                    "documents": rows,
                }
            ).data,
            status=201 if created else 200,
        )


class TransferSheetRowInput(StrictInput, serializers.Serializer):
    from_warehouse_code = serializers.CharField(max_length=32)
    to_warehouse_code = serializers.CharField(max_length=32)
    item_code = serializers.CharField(max_length=32)
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal(".000001")
    )


class IssueSheetRowInput(StrictInput, serializers.Serializer):
    warehouse_code = serializers.CharField(max_length=32)
    item_code = serializers.CharField(max_length=32)
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal(".000001")
    )


class TransferImportInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    reason = serializers.CharField(max_length=1000)
    reference = serializers.CharField(max_length=160, allow_blank=True, default="")
    rows = TransferSheetRowInput(many=True, min_length=1, max_length=MAX_OPENING_IMPORT)


class IssueImportInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    reason = serializers.CharField(max_length=1000)
    reference = serializers.CharField(max_length=160, allow_blank=True, default="")
    rows = IssueSheetRowInput(many=True, min_length=1, max_length=MAX_OPENING_IMPORT)


class StockSheetPreviewRow(serializers.Serializer):
    line = serializers.IntegerField()
    item_code = serializers.CharField()
    quantity = serializers.CharField(allow_null=True)
    on_hand = serializers.CharField(allow_null=True)
    reserved = serializers.CharField(allow_null=True)
    available = serializers.CharField(allow_null=True)
    errors = serializers.ListField(child=serializers.CharField())


class TransferSheetPreviewRow(StockSheetPreviewRow):
    from_warehouse_code = serializers.CharField()
    to_warehouse_code = serializers.CharField()


class IssueSheetPreviewRow(StockSheetPreviewRow):
    warehouse_code = serializers.CharField()


class TransferSheetCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    valid = serializers.BooleanField()
    lines = TransferSheetPreviewRow(many=True)
    issues = ImportIssue(many=True)


class IssueSheetCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    valid = serializers.BooleanField()
    lines = IssueSheetPreviewRow(many=True)
    issues = ImportIssue(many=True)


class StockSheetImportRead(serializers.Serializer):
    import_token = serializers.UUIDField()
    count = serializers.IntegerField()
    documents = StockDocumentRead(many=True)


def sheet_preview(request, company_id, kind, row_schema, read_schema):
    require_permission(request.user, company_id, GRANTS[kind])
    upload = inputs(OpeningStockCsvUpload, request)
    count, rows, issues = csv_rows(upload["file"], row_schema, max_rows=MAX_OPENING_IMPORT)
    lines = preview_rows(request.user, company_id, kind, rows)
    issues.extend(
        {"line": line["line"], "message": message} for line in lines for message in line["errors"]
    )
    result = {
        "rows": count,
        "valid": not issues,
        "lines": lines,
        "issues": sorted(issues, key=lambda issue: issue["line"]),
    }
    return Response(read_schema(result).data)


def sheet_import(request, company_id, kind, input_schema):
    require_permission(request.user, company_id, "inventory.read")
    data = inputs(input_schema, request)
    posted, created = import_stock_sheet(
        request.user,
        company_id,
        kind,
        data["client_token"],
        data["reason"],
        data["reference"],
        data["rows"],
    )
    rows = documents(company_id).prefetch_related("entries__warehouse")
    rows = rows.filter(pk__in=[row.pk for row in posted]).order_by("number")
    return Response(
        StockSheetImportRead(
            {"import_token": data["client_token"], "count": len(posted), "documents": rows}
        ).data,
        status=201 if created else 200,
    )


class TransferSheetCsv(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="stock_transfer_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, GRANTS["transfer"])
        return csv_template(TransferSheetRowInput, "tessuvra-stock-transfer-template.csv")

    @extend_schema(
        operation_id="stock_transfer_csv_preview",
        request=OpeningStockCsvUpload,
        responses={200: TransferSheetCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        return sheet_preview(
            request, company_id, "transfer", TransferSheetRowInput, TransferSheetCsvPreview
        )


class TransferSheetImport(TenantAPIView):
    @extend_schema(
        operation_id="stock_transfer_import",
        request=TransferImportInput,
        responses={201: StockSheetImportRead, 200: StockSheetImportRead, **ERRORS},
    )
    def post(self, request, company_id):
        return sheet_import(request, company_id, "transfer", TransferImportInput)


class IssueSheetCsv(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="stock_issue_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, GRANTS["issue"])
        return csv_template(IssueSheetRowInput, "tessuvra-stock-issue-template.csv")

    @extend_schema(
        operation_id="stock_issue_csv_preview",
        request=OpeningStockCsvUpload,
        responses={200: IssueSheetCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        return sheet_preview(request, company_id, "issue", IssueSheetRowInput, IssueSheetCsvPreview)


class IssueSheetImport(TenantAPIView):
    @extend_schema(
        operation_id="stock_issue_import",
        request=IssueImportInput,
        responses={201: StockSheetImportRead, 200: StockSheetImportRead, **ERRORS},
    )
    def post(self, request, company_id):
        return sheet_import(request, company_id, "issue", IssueImportInput)


class StockDocumentDetail(TenantAPIView):
    @extend_schema(
        operation_id="stock_documents_retrieve", responses={200: StockDocumentRead, **ERRORS}
    )
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, "inventory.read")
        row = get_object_or_404(
            documents(company_id).prefetch_related("entries__warehouse"), pk=record_id
        )
        return Response(StockDocumentRead(row).data)


class StockDocumentReverse(TenantAPIView):
    @extend_schema(
        operation_id="stock_documents_reverse",
        request=CancelInput,
        responses={200: StockDocumentRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "inventory.reverse")
        row = reverse_document(request.user, company_id, record_id, **inputs(CancelInput, request))
        row = documents(company_id).prefetch_related("entries__warehouse").get(pk=row.pk)
        return Response(StockDocumentRead(row).data)


class ReceiptReturnSource(TenantAPIView):
    @extend_schema(
        operation_id="receipt_return_source", responses={200: ReturnSourceRead, **ERRORS}
    )
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, "inventory.read")
        require_permission(request.user, company_id, "purchasing.read")
        row = get_object_or_404(
            GoodsReceipt.objects.select_related("warehouse"), company_id=company_id, pk=record_id
        )
        totals = returned_quantities(row.pk)
        lines = []
        for line in row.lines.filter(item__kind="stock").select_related("order_line"):
            returned = totals.get(str(line.pk), Decimal(0))
            snapshot = line.order_line.snapshot
            lines.append(
                {
                    "id": line.pk,
                    "item_code": snapshot["item_code"],
                    "item_name": snapshot["item_name"],
                    "unit_code": snapshot["unit_code"],
                    "quantity": line.quantity,
                    "returned_quantity": returned,
                    "returnable_quantity": Decimal(0)
                    if row.reversed_at
                    else line.quantity - returned,
                }
            )
        return Response(
            ReturnSourceRead(
                {
                    "id": row.pk,
                    "number": row.number,
                    "version": row.version,
                    "order_id": row.order_id,
                    "warehouse_code": row.warehouse.code if row.warehouse else None,
                    "reversed_at": row.reversed_at,
                    "lines": lines,
                }
            ).data
        )
