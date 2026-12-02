from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from foundation.csv_import import ImportIssue, csv_rows, csv_template
from masters.api import ERRORS

from .api import RequisitionRead, read, rows
from .imports import MAX_REQUISITION_IMPORT, import_requisition, preview_requisition_lines


class RequisitionCsvRow(StrictInput, serializers.Serializer):
    item_code = serializers.CharField(max_length=32)
    quantity = serializers.CharField(max_length=40)
    note = serializers.CharField(max_length=500, required=False, allow_blank=True)


class RequisitionCsvUpload(StrictInput, serializers.Serializer):
    file = serializers.FileField(max_length=255)
    supplier_id = serializers.UUIDField(required=False)
    work_reference_id = serializers.UUIDField(required=False)


class RequisitionImportInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    title = serializers.CharField(max_length=160)
    purpose = serializers.CharField(max_length=2000, allow_blank=True, default="")
    needed_by = serializers.DateField(allow_null=True, default=None)
    supplier_id = serializers.UUIDField(allow_null=True, default=None)
    work_reference_id = serializers.UUIDField(allow_null=True, default=None)
    lines = RequisitionCsvRow(many=True, min_length=1, max_length=MAX_REQUISITION_IMPORT)


class RequisitionPreviewLine(serializers.Serializer):
    line = serializers.IntegerField()
    item_code = serializers.CharField(allow_blank=True)
    item_name = serializers.CharField(allow_blank=True)
    unit_code = serializers.CharField(allow_blank=True)
    quantity = serializers.CharField(allow_null=True)
    note = serializers.CharField(allow_blank=True)
    errors = serializers.ListField(child=serializers.CharField())


class RequisitionCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    valid = serializers.BooleanField()
    header_errors = serializers.ListField(child=serializers.CharField())
    lines = RequisitionPreviewLine(many=True)
    issues = ImportIssue(many=True)


def validate(cls, data):
    serializer = cls(data=data)
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


class RequisitionCsv(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="requisitions_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "purchasing.create")
        require_permission(request.user, company_id, "purchasing.read")
        return csv_template(RequisitionCsvRow, "tessuvra-requisition-template.csv")

    @extend_schema(
        operation_id="requisitions_csv_preview",
        request=RequisitionCsvUpload,
        responses={200: RequisitionCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "purchasing.create")
        upload = validate(RequisitionCsvUpload, request.data)
        count, parsed, issues = csv_rows(
            upload["file"], RequisitionCsvRow, max_rows=MAX_REQUISITION_IMPORT
        )
        header = {key: value for key, value in upload.items() if key != "file"}
        summary = preview_requisition_lines(request.user, company_id, header, parsed)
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
        return Response(RequisitionCsvPreview(result).data)


class RequisitionImport(TenantAPIView):
    @extend_schema(
        operation_id="requisitions_import",
        request=RequisitionImportInput,
        responses={201: RequisitionRead, 200: RequisitionRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "purchasing.create")
        require_permission(request.user, company_id, "purchasing.read")
        data = validate(RequisitionImportInput, request.data)
        token = data.pop("client_token")
        lines = data.pop("lines")
        record, created = import_requisition(request.user, company_id, token, data, lines)
        return Response(
            read(rows(company_id).get(pk=record.pk), request.user, company_id),
            status=201 if created else 200,
        )
