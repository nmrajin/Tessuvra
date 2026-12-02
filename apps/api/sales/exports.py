from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema

from foundation.access import require_permission
from foundation.csv_export import (
    CsvExportView,
    ReportExportLimit,
    csv_response,
    export_filename,
    fetch_rows,
    reject_page,
)
from foundation.schema import ERRORS
from foundation.services import audit

from .api import SalesOrderSummary, list_search, order_list_rows

HEADER = [
    "Order number",
    "Created",
    "Customer code",
    "Customer name",
    "Reference",
    "Currency",
    "Total",
    "Status",
]


class SalesOrdersExport(CsvExportView):
    @extend_schema(
        operation_id="sales_orders_list_export",
        parameters=[OpenApiParameter("search", str)],
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        from accounting.valuation import company_day

        member = require_permission(request.user, company_id, "sales.read")
        require_permission(request.user, company_id, "orders.export")
        reject_page(request.query_params.dict())
        search = list_search(request)
        rows = fetch_rows(order_list_rows(company_id, search), error=ReportExportLimit)
        body = [
            [
                row["number"],
                row["created_at"],
                row["customer_snapshot"]["code"],
                row["customer_snapshot"]["name"],
                row["reference"],
                row["currency"],
                row["total"],
                row["status"],
            ]
            for row in SalesOrderSummary(rows, many=True).data
        ]
        audit(
            member.company,
            request.user,
            "sales.report_exported",
            member.company,
            report="sales_orders",
            filters={"search": search} if search else {},
            rows=len(rows),
        )
        return csv_response(
            export_filename("sales-orders", member.company, company_day(member.company)),
            HEADER,
            body,
        )
