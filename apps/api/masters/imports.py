import csv
from io import StringIO

from django.http import HttpResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from foundation.api import StrictInput, TenantAPIView

from .api import ERRORS, ItemCreate, PartnerCreate, UnitCreate
from .models import Item, Partner, Unit
from .services import require_master_import, save_master_batch

MAX_BYTES = 512 * 1024
MAX_ROWS = 200


class ItemImportRow(ItemCreate):
    base_unit_id = None
    base_unit_code = serializers.RegexField(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", max_length=32)


IMPORTS = {
    "units": (Unit, UnitCreate),
    "items": (Item, ItemImportRow),
    "partners": (Partner, PartnerCreate),
}


class ImportUpload(StrictInput, serializers.Serializer):
    file = serializers.FileField(max_length=255)
    mode = serializers.ChoiceField(choices=["preview", "import"])


class ImportIssue(serializers.Serializer):
    line = serializers.IntegerField()
    message = serializers.CharField()


class ImportResult(serializers.Serializer):
    rows = serializers.IntegerField()
    created = serializers.IntegerField()
    issues = ImportIssue(many=True)


def csv_rows(upload, row_schema):
    raw = upload.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise serializers.ValidationError({"file": ["Choose a CSV file up to 512 KiB."]})
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise serializers.ValidationError({"file": ["Save the CSV in UTF-8 encoding."]}) from error
    if "\0" in content:
        raise serializers.ValidationError({"file": ["The file contains invalid text."]})
    reader = csv.reader(StringIO(content, newline=""), strict=True)
    fields = row_schema().fields
    required = {name for name, field in fields.items() if field.required}
    line = 1
    count = 0
    rows = []
    issues = []
    try:
        header = [name.strip() for name in next(reader, [])]
        if (
            not required.issubset(header)
            or set(header) - set(fields)
            or len(set(header)) != len(header)
        ):
            raise serializers.ValidationError(
                {"file": ["Use the template headers, including all required columns."]}
            )
        while True:
            line = reader.line_num + 1
            cells = next(reader, None)
            if cells is None:
                break
            if not any(cell.strip() for cell in cells):
                continue
            count += 1
            if count > MAX_ROWS:
                raise serializers.ValidationError(
                    {"file": ["Split the CSV into batches of 200 rows."]}
                )
            if len(cells) != len(header):
                issues.append(
                    {"line": line, "message": "The row does not match the header columns."}
                )
                continue
            data = row_schema(
                data={name: cell for name, cell in zip(header, cells, strict=True) if cell.strip()}
            )
            if data.is_valid():
                rows.append((line, data.validated_data))
            else:
                issues.extend(
                    {"line": line, "message": f"{field}: {message}"}
                    for field, errors in data.errors.items()
                    for message in errors
                )
    except csv.Error as error:
        raise serializers.ValidationError(
            {"file": [f"Check the CSV format around line {line}."]}
        ) from error
    if not count:
        raise serializers.ValidationError({"file": ["Add at least one record below the headers."]})
    return count, rows, issues


COLLECTION = OpenApiParameter(
    "collection", str, location=OpenApiParameter.PATH, enum=list(IMPORTS), required=True
)


class MasterImport(TenantAPIView):
    parser_classes = [MultiPartParser]

    def authorized_collection(self, request, company_id, collection):
        if collection not in IMPORTS:
            raise NotFound("Choose units, items or partners.")
        model, row_schema = IMPORTS[collection]
        require_master_import(request.user, company_id, model)
        return model, row_schema

    @extend_schema(
        operation_id="master_data_import_template",
        parameters=[COLLECTION],
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id, collection):
        _, row_schema = self.authorized_collection(request, company_id, collection)
        output = StringIO(newline="")
        csv.writer(output).writerow(row_schema().fields)
        response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (
            f'attachment; filename="tessuvra-{collection}-template.csv"'
        )
        return response

    @extend_schema(
        operation_id="master_data_import",
        parameters=[COLLECTION],
        request=ImportUpload,
        responses={200: ImportResult, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id, collection):
        model, row_schema = self.authorized_collection(request, company_id, collection)
        upload = ImportUpload(data=request.data)
        upload.is_valid(raise_exception=True)
        count, rows, issues = csv_rows(upload.validated_data["file"], row_schema)
        preview = upload.validated_data["mode"] == "preview"
        issues.extend(
            save_master_batch(
                model, request.user, company_id, rows, preview=preview or bool(issues)
            )
        )
        return Response(
            {
                "rows": count,
                "created": count if not preview and not issues else 0,
                "issues": sorted(issues, key=lambda issue: issue["line"]),
            }
        )
