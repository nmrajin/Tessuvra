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
from foundation.services import audit
from masters.api import ERRORS

from .fulfillment_api import ListQuery, OrderSummary, order_list_rows, params

HEADER = [
    "Order number",
    "Created",
    "Requisition number",
    "Requisition title",
    "Supplier code",
    "Supplier name",
    "Currency",
    "Total",
    "Status",
]


class PurchaseOrdersExport(CsvExportView):
    @extend_schema(
        operation_id="purchase_orders_list_export",
        parameters=[OpenApiParameter("search", str)],
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        from accounting.valuation import company_day

        member = require_permission(request.user, company_id, "purchasing.read")
        require_permission(request.user, company_id, "orders.export")
        reject_page(request.query_params.dict())
        query = params(ListQuery, request)
        rows = fetch_rows(order_list_rows(company_id, query), error=ReportExportLimit)
        body = [
            [
                row["number"],
                row["created_at"],
                row["requisition_number"],
                row["title"],
                row["supplier_snapshot"].get("code", ""),
                row["supplier_snapshot"].get("name", ""),
                row["currency"],
                row["total"],
                row["status"],
            ]
            for row in OrderSummary(rows, many=True).data
        ]
        audit(
            member.company,
            request.user,
            "purchasing.report_exported",
            member.company,
            report="purchase_orders",
            filters={k: str(v) for k, v in query.items()},
            rows=len(rows),
        )
        return csv_response(
            export_filename("purchase-orders", member.company, company_day(member.company)),
            HEADER,
            body,
        )
