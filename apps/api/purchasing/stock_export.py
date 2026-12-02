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

from .fulfillment_api import StockBalanceRead, StockQuery, params, stock_balance_rows

COLUMNS = {
    "Warehouse code": "warehouse_code",
    "Item code": "item_code",
    "Item name": "item_name",
    "Unit": "unit_code",
    "Quantity": "quantity",
    "Reserved quantity": "reserved_quantity",
    "Available quantity": "available_quantity",
}


class StockBalancesExport(CsvExportView):
    @extend_schema(
        operation_id="stock_balances_list_export",
        parameters=[
            OpenApiParameter("search", str),
            OpenApiParameter("warehouse_id", OpenApiTypes.UUID),
            OpenApiParameter("item_id", OpenApiTypes.UUID),
        ],
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        from accounting.valuation import company_day

        member = require_permission(request.user, company_id, "inventory.read")
        require_permission(request.user, company_id, "inventory.export")
        reject_page(request.query_params.dict())
        query = params(StockQuery, request)
        rows = fetch_rows(stock_balance_rows(company_id, query), error=ReportExportLimit)
        body = [
            [row[key] for key in COLUMNS.values()] for row in StockBalanceRead(rows, many=True).data
        ]
        audit(
            member.company,
            request.user,
            "inventory.report_exported",
            member.company,
            report="stock_balances",
            filters={k: str(v) for k, v in query.items()},
            rows=len(rows),
        )
        return csv_response(
            export_filename("stock-balances", member.company, company_day(member.company)),
            list(COLUMNS),
            body,
        )
