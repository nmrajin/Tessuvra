import re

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
from .stock_card import SOURCE_LABELS, StockCardRead, stock_card_report
from .stock_card import query_parameters as card_parameters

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


CARD_COLUMNS = [
    "Warehouse code",
    "Item code",
    "Item name",
    "Unit",
    "Date",
    "Source",
    "Document",
    "Reference",
    "Quantity in",
    "Quantity out",
    "Running quantity",
    "Value in",
    "Value out",
    "Running value",
    "Reverses movement",
    "Reversed by movement",
]


def blank(value):
    return "" if value is None else value


class StockCardExport(CsvExportView):
    @extend_schema(
        operation_id="stock_card_export",
        parameters=card_parameters(),
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        require_permission(request.user, company_id, "inventory.read")
        require_permission(request.user, company_id, "inventory.export")
        with stock_card_report(request.user, company_id, raw) as (member, warehouse, item, payload):
            data = StockCardRead(payload).data
            lead = [warehouse.code, item.code, item.name, data["item"]["unit_code"]]
            valued = data["valuation_active"]
            body = [
                [
                    *lead,
                    data["from"],
                    "Opening balance",
                    *["", ""],
                    "",
                    "",
                    data["opening_quantity"],
                    "",
                    "",
                    blank(data["opening_value"]),
                    "",
                    "",
                ]
            ]
            for line in data["lines"]:
                body.append(
                    [
                        *lead,
                        line["date"],
                        SOURCE_LABELS[line["source"]],
                        line["number"],
                        line["reference"],
                        line["quantity_in"],
                        line["quantity_out"],
                        line["running_quantity"],
                        blank(line["value_in"]),
                        blank(line["value_out"]),
                        blank(line["running_value"]),
                        blank(line["reverses_id"]),
                        blank(line["reversal_id"]),
                    ]
                )
            body.append(
                [
                    *lead,
                    data["to"],
                    "Closing balance",
                    "",
                    "",
                    data["total_in"],
                    data["total_out"],
                    data["closing_quantity"],
                    "",
                    "",
                    blank(data["closing_value"]) if valued else "",
                    "",
                    "",
                ]
            )
            audit(
                member.company,
                request.user,
                "inventory.report_exported",
                member.company,
                report="stock_card",
                filters={
                    "warehouse_id": str(warehouse.pk),
                    "item_id": str(item.pk),
                    "from": str(data["from"]),
                    "to": str(data["to"]),
                },
                rows=len(data["lines"]),
            )
            safe = [re.sub(r"[^A-Za-z0-9._-]", "-", value) for value in (warehouse.code, item.code)]
            return csv_response(
                f"tessuvra-stock-card-{safe[0]}-{safe[1]}-{data['to']}.csv", CARD_COLUMNS, body
            )
