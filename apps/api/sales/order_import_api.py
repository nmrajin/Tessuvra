from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from foundation.csv_import import ImportIssue, csv_rows, csv_template
from foundation.schema import ERRORS

from .api import SalesOrderRead, details
from .imports import MAX_SALES_IMPORT, import_sales_order, preview_sales_lines


class SalesCsvRow(StrictInput, serializers.Serializer):
    item_code = serializers.CharField(max_length=32)
    quantity = serializers.CharField(max_length=40)
    unit_price = serializers.CharField(max_length=40)


class SalesCsvUpload(StrictInput, serializers.Serializer):
    file = serializers.FileField(max_length=255)
    customer_id = serializers.UUIDField()
    reference = serializers.CharField(max_length=100, required=False, allow_blank=True)
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True)


class SalesImportInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    customer_id = serializers.UUIDField()
    reference = serializers.CharField(max_length=100, allow_blank=True, default="")
    note = serializers.CharField(max_length=1000, allow_blank=True, default="")
    lines = SalesCsvRow(many=True, min_length=1, max_length=MAX_SALES_IMPORT)


class SalesPreviewLine(serializers.Serializer):
    line = serializers.IntegerField()
    item_code = serializers.CharField(allow_blank=True)
    item_name = serializers.CharField(allow_blank=True)
    unit_code = serializers.CharField(allow_blank=True)
    quantity = serializers.CharField(allow_null=True)
    unit_price = serializers.CharField(allow_null=True)
    amount = serializers.CharField(allow_null=True)
    errors = serializers.ListField(child=serializers.CharField())


class SalesCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    valid = serializers.BooleanField()
    currency = serializers.CharField()
    total = serializers.CharField()
    header_errors = serializers.ListField(child=serializers.CharField())
    lines = SalesPreviewLine(many=True)
    issues = ImportIssue(many=True)


def validate(cls, data):
    serializer = cls(data=data)
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


class SalesOrderCsv(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="sales_orders_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "sales.order")
        require_permission(request.user, company_id, "sales.read")
        return csv_template(SalesCsvRow, "tessuvra-sales-order-template.csv")

    @extend_schema(
        operation_id="sales_orders_csv_preview",
        request=SalesCsvUpload,
        responses={200: SalesCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "sales.order")
        upload = validate(SalesCsvUpload, request.data)
        count, parsed, issues = csv_rows(upload["file"], SalesCsvRow, max_rows=MAX_SALES_IMPORT)
        header = {key: value for key, value in upload.items() if key != "file"}
        summary = preview_sales_lines(request.user, company_id, header, parsed)
        issues.extend(
            {"line": row["line"], "message": message}
            for row in summary["lines"]
            for message in row["errors"]
        )
        issues.extend({"line": 0, "message": message} for message in summary["header_errors"])
        result = {
            "rows": count,
            "valid": not issues,
            **summary,
            "issues": sorted(issues, key=lambda issue: issue["line"]),
        }
        return Response(SalesCsvPreview(result).data)


class SalesOrderImport(TenantAPIView):
    @extend_schema(
        operation_id="sales_orders_import",
        request=SalesImportInput,
        responses={201: SalesOrderRead, 200: SalesOrderRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "sales.order")
        data = validate(SalesImportInput, request.data)
        token = data.pop("client_token")
        lines = data.pop("lines")
        order, created = import_sales_order(request.user, company_id, token, data, lines)
        return Response(details(company_id, order.pk), status=201 if created else 200)
