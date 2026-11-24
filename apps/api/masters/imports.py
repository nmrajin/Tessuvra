from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from foundation.api import StrictInput, TenantAPIView
from foundation.csv_import import ImportIssue, csv_rows, csv_template

from .api import ERRORS, ItemCreate, PartnerCreate, UnitCreate
from .models import Item, Partner, Unit
from .services import require_master_import, save_master_batch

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


class ImportResult(serializers.Serializer):
    rows = serializers.IntegerField()
    created = serializers.IntegerField()
    issues = ImportIssue(many=True)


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
        return csv_template(row_schema, f"tessuvra-{collection}-template.csv")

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
        count, rows, issues = csv_rows(upload.validated_data["file"], row_schema, max_rows=MAX_ROWS)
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
