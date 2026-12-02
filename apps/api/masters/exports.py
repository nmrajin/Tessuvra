from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound

from foundation.access import require_permission
from foundation.csv_export import CsvExportView, csv_response, fetch_rows
from foundation.csv_export import ExportLimit as BaseExportLimit
from foundation.services import audit

from .api import ERRORS, ItemQuery, MasterQuery, PartnerQuery, master_rows
from .models import Item, Partner, Unit

MAX_ROWS = 5000
COMMON_COLUMNS = ("code", "name", "is_active")
EXPORTS = {
    "units": (Unit, MasterQuery, (*COMMON_COLUMNS, "decimal_places")),
    "items": (Item, ItemQuery, (*COMMON_COLUMNS, "kind", "base_unit__code", "description")),
    "partners": (
        Partner,
        PartnerQuery,
        (*COMMON_COLUMNS, "is_customer", "is_supplier", "email", "phone", "address"),
    ),
}


class ExportLimit(BaseExportLimit):
    default_code = "master_export_limit"


class MasterExport(CsvExportView):
    @extend_schema(
        operation_id="master_data_export",
        parameters=[
            OpenApiParameter(
                "collection", str, location=OpenApiParameter.PATH, enum=list(EXPORTS), required=True
            ),
            OpenApiParameter("search", str),
            OpenApiParameter("active", bool),
            OpenApiParameter("kind", str, enum=["stock", "service"]),
            OpenApiParameter("role", str, enum=["customer", "supplier", "both"]),
        ],
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id, collection):
        if collection not in EXPORTS:
            raise NotFound("Choose units, items or partners.")
        access = "partners" if collection == "partners" else "catalog"
        require_permission(request.user, company_id, f"{access}.read")
        member = require_permission(request.user, company_id, f"{access}.export")
        model, schema, columns = EXPORTS[collection]
        raw = request.query_params.dict()
        if "page" in raw:
            raise serializers.ValidationError("Select export filters without a page.")
        query = schema(data=raw)
        query.is_valid(raise_exception=True)
        rows = fetch_rows(
            master_rows(model, company_id, query.validated_data).values_list(*columns),
            MAX_ROWS,
            ExportLimit,
        )
        header = ["base_unit_code" if field == "base_unit__code" else field for field in columns]
        audit(
            member.company,
            request.user,
            "masters.exported",
            member.company,
            kind=collection,
            rows=len(rows),
        )
        return csv_response(f"tessuvra-{collection}.csv", header, rows)
