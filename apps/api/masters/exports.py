import csv
from io import StringIO

from django.http import HttpResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound
from rest_framework.renderers import JSONRenderer

from foundation.access import require_permission
from foundation.api import TenantAPIView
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


class ExportLimit(APIException):
    status_code = 409
    default_code = "master_export_limit"
    default_detail = "This export exceeds 5,000 records. Narrow the filters and try again."


def text_cell(value):
    if (
        isinstance(value, str)
        and value
        and (
            value[0] in "\t\n\r"
            or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
        )
    ):
        return "'" + value
    return value


class MasterExport(TenantAPIView):
    def perform_content_negotiation(self, request, force=False):
        # Successful exports construct a CSV attachment. DRF renders errors as JSON.
        renderer = JSONRenderer()
        return renderer, renderer.media_type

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
        rows = list(
            master_rows(model, company_id, query.validated_data).values_list(*columns)[
                : MAX_ROWS + 1
            ]
        )
        if len(rows) > MAX_ROWS:
            raise ExportLimit()
        out = StringIO(newline="")
        writer = csv.writer(out, quoting=csv.QUOTE_ALL)
        writer.writerow(
            ["base_unit_code" if field == "base_unit__code" else field for field in columns]
        )
        writer.writerows([text_cell(value) for value in row] for row in rows)
        audit(
            member.company,
            request.user,
            "masters.exported",
            member.company,
            kind=collection,
            rows=len(rows),
        )
        response = HttpResponse(
            out.getvalue().encode("utf-8-sig"), content_type="text/csv; charset=utf-8"
        )
        response["Content-Disposition"] = f'attachment; filename="tessuvra-{collection}.csv"'
        return response
