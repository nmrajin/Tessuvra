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
    flag,
    reject_page,
)
from foundation.services import audit
from masters.api import ERRORS

from .account_activity import (
    AccountActivityRead,
    account_activity_report,
)
from .account_activity import query_parameters as activity_parameters
from .analysis import (
    PurchaseAnalysisRead,
    SalesAnalysisRead,
    purchase_analysis_report,
    sales_analysis_report,
)
from .analysis import query_parameters as analysis_parameters
from .api import TrialRead, trial_report
from .payables_api import SupplierAgingRead, supplier_aging_report
from .receivables_api import CustomerAgingRead, customer_aging_report
from .services import report_scope
from .statements import (
    CustomerStatementRead,
    SupplierStatementRead,
    customer_statement_report,
    query_parameters,
    supplier_statement_report,
)

AS_OF = OpenApiParameter("as_of", OpenApiTypes.DATE, required=True)
RESPONSES = {(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS}
BUCKETS = {
    "Current": "current",
    "Overdue 1-30 days": "overdue_1_30",
    "Overdue 31-60 days": "overdue_31_60",
    "Overdue 61-90 days": "overdue_61_90",
    "Overdue 91+ days": "overdue_91_plus",
    "Credits": "",
    "Net": "net",
}


def record(member, request, report, meta, rows):
    audit(
        member.company,
        request.user,
        "accounting.report_exported",
        member.company,
        report=report,
        as_of=meta["as_of"].isoformat(),
        rows=len(rows),
    )


class TrialBalanceExport(CsvExportView):
    @extend_schema(
        operation_id="trial_balance_export",
        parameters=[AS_OF],
        responses=RESPONSES,
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        reject_page(raw)
        require_permission(request.user, company_id, "finance.export")
        with report_scope(request.user, company_id) as member:
            rows, meta = trial_report(member, company_id, raw)
            rows = fetch_rows(rows, error=ReportExportLimit)
            data = TrialRead(
                {"count": len(rows), "next": None, "previous": None, "results": rows, **meta}
            ).data
            lead = [meta["as_of"].isoformat(), data["currency"]]
            keys = ["debit_total", "credit_total", "balance_debit", "balance_credit"]
            body = [
                [
                    *lead,
                    row["code"],
                    row["name"],
                    row["kind"],
                    flag(row["is_active"]),
                    *(row[k] for k in keys),
                ]
                for row in data["results"]
            ]
            totals = [data[k] for k in ["total_debits", "total_credits"]] + [
                data[k] for k in ["total_balance_debits", "total_balance_credits"]
            ]
            body.append([*lead, "Total", "", "", "", *totals])
            record(member, request, "trial_balance", meta, rows)
            return csv_response(
                export_filename("trial-balance", member.company, meta["as_of"]),
                [
                    "As of",
                    "Currency",
                    "Account code",
                    "Account name",
                    "Account type",
                    "Active",
                    "Debit total",
                    "Credit total",
                    "Balance debit",
                    "Balance credit",
                ],
                body,
            )


def aging_csv(request, member, grouped, meta, read_class, party):
    rows = fetch_rows(grouped, error=ReportExportLimit)
    data = read_class(
        {**meta, "count": len(rows), "next": None, "previous": None, "results": rows}
    ).data
    keys = [*BUCKETS.values()]
    keys[5] = f"{party}_credits"
    lead = [data["as_of"], data["currency"]]
    body = [
        [*lead, row[f"{party}_code"], row[f"{party}_name"], *(row[key] for key in keys)]
        for row in data["results"]
    ]
    body.append([*lead, "Total", "", *(data["totals"][key] for key in keys)])
    blanks = [""] * (len(keys) - 1)
    body.append([*lead, "Ledger control total", "", *blanks, data["ledger_total"]])
    body.append([*lead, "Difference", "", *blanks, data["difference"]])
    record(member, request, f"{party}_aging", meta, rows)
    header = ["As of", "Currency", f"{party.title()} code", f"{party.title()} name", *BUCKETS]
    return csv_response(
        export_filename(f"{party}-aging", member.company, meta["as_of"]), header, body
    )


class SupplierAgingExport(CsvExportView):
    @extend_schema(operation_id="payables_aging_export", parameters=[AS_OF], responses=RESPONSES)
    def get(self, request, company_id):
        raw = request.query_params.dict()
        reject_page(raw)
        require_permission(request.user, company_id, "finance.export")
        with supplier_aging_report(request.user, company_id, raw) as (member, grouped, meta):
            return aging_csv(
                request,
                member,
                grouped,
                meta,
                SupplierAgingRead,
                "supplier",
            )


class CustomerAgingExport(CsvExportView):
    @extend_schema(operation_id="receivables_aging_export", parameters=[AS_OF], responses=RESPONSES)
    def get(self, request, company_id):
        raw = request.query_params.dict()
        reject_page(raw)
        require_permission(request.user, company_id, "finance.export")
        with customer_aging_report(request.user, company_id, raw) as (member, grouped, meta):
            return aging_csv(
                request,
                member,
                grouped,
                meta,
                CustomerAgingRead,
                "customer",
            )


def statement_csv(request, member, partner, payload, read_class, party):
    data = read_class(payload).data
    lead = [partner.code, partner.name, data["currency"]]
    day_from, day_to = data["from"], data["to"]
    body = [[*lead, day_from, "Opening balance", "", "", "", "", "", data["opening_balance"]]]
    body += [
        [
            *lead,
            line["date"],
            line["kind"],
            line["reference"],
            line["applies_to"],
            line["due_date"] or "",
            line["increase"],
            line["decrease"],
            line["balance"],
        ]
        for line in data["lines"]
    ]
    body.append([*lead, day_to, "Closing balance", "", "", "", "", "", data["closing_balance"]])
    audit(
        member.company,
        request.user,
        "accounting.report_exported",
        member.company,
        report=f"{party}_statement",
        **{f"{party}_id": str(partner.pk)},
        date_from=day_from,
        date_to=day_to,
        rows=len(data["lines"]),
    )
    header = [
        f"{party.title()} code",
        f"{party.title()} name",
        "Currency",
        "Date",
        "Document",
        "Reference",
        "Applies to",
        "Due date",
        "Increase",
        "Decrease",
        "Balance",
    ]
    return csv_response(
        f"tessuvra-{party}-statement-{re.sub(r'[^A-Za-z0-9._-]', '-', partner.code)}-{day_to}.csv",
        header,
        body,
    )


class CustomerStatementExport(CsvExportView):
    @extend_schema(
        operation_id="receivables_statement_export",
        parameters=query_parameters("customer_id"),
        responses=RESPONSES,
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        require_permission(request.user, company_id, "finance.export")
        with customer_statement_report(request.user, company_id, raw) as (member, customer, data):
            return statement_csv(request, member, customer, data, CustomerStatementRead, "customer")


class SupplierStatementExport(CsvExportView):
    @extend_schema(
        operation_id="payables_statement_export",
        parameters=query_parameters("supplier_id"),
        responses=RESPONSES,
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        require_permission(request.user, company_id, "finance.export")
        with supplier_statement_report(request.user, company_id, raw) as (member, supplier, data):
            return statement_csv(request, member, supplier, data, SupplierStatementRead, "supplier")


class AccountActivityExport(CsvExportView):
    @extend_schema(
        operation_id="account_activity_export",
        parameters=activity_parameters(),
        responses=RESPONSES,
    )
    def get(self, request, company_id, record_id):
        raw = request.query_params.dict()
        require_permission(request.user, company_id, "finance.export")
        with account_activity_report(request.user, company_id, record_id, raw) as (
            member,
            account,
            payload,
        ):
            data = AccountActivityRead(payload).data
            lead = [account.code, account.name, data["currency"]]
            day_from, day_to = data["from"], data["to"]
            blank = ["", "", "", "", "", ""]
            body = [[*lead, day_from, "Opening balance", *blank, data["opening_balance"]]]
            body += [
                [
                    *lead,
                    line["entry_date"],
                    line["number"] or "",
                    line["origin"],
                    line["reference"],
                    line["description"],
                    line["memo"],
                    line["debit"],
                    line["credit"],
                    line["balance"],
                ]
                for line in data["lines"]
            ]
            body.append(
                [
                    *lead,
                    day_to,
                    "Closing balance",
                    "",
                    "",
                    "",
                    "",
                    data["total_debits"],
                    data["total_credits"],
                    data["closing_balance"],
                ]
            )
            audit(
                member.company,
                request.user,
                "accounting.report_exported",
                member.company,
                report="account_activity",
                account_id=str(account.pk),
                date_from=day_from,
                date_to=day_to,
                rows=len(data["lines"]),
            )
            header = [
                "Account code",
                "Account name",
                "Currency",
                "Date",
                "Journal",
                "Origin",
                "Reference",
                "Description",
                "Memo",
                "Debit",
                "Credit",
                "Balance",
            ]
            safe = re.sub(r"[^A-Za-z0-9._-]", "-", account.code)
            return csv_response(f"tessuvra-account-{safe}-{day_to}.csv", header, body)


def analysis_csv(request, member, payload, read_class, *, party, measure, report, slug):
    data = read_class(payload).data
    by_item = data["group"] == "item"
    subject = "Item" if by_item else party.title()
    day_from, day_to = data["from"], data["to"]
    lead = [day_from, day_to, data["currency"]]
    keys = [measure, "credits", "net", f"quantity_{measure}", "quantity_credited"]

    def cells(source):
        return [source[key] if source[key] is not None else "" for key in keys]

    body = [
        [*lead, row["code"], row["name"], *cells(row), row["average_net_price"] or ""]
        for row in data["results"]
    ]
    body.append([*lead, "Total", "", *cells(data["totals"]), ""])
    audit(
        member.company,
        request.user,
        "accounting.report_exported",
        member.company,
        report=report,
        group=data["group"],
        date_from=day_from,
        date_to=day_to,
        rows=len(data["results"]),
    )
    header = [
        "From",
        "To",
        "Currency",
        f"{subject} code",
        f"{subject} name",
        measure.title(),
        "Credits",
        "Net",
        f"Quantity {measure}",
        "Quantity credited",
        "Average net price",
    ]
    return csv_response(
        f"tessuvra-{slug}-analysis-{data['group']}-{day_from}-{day_to}.csv", header, body
    )


class SalesAnalysisExport(CsvExportView):
    @extend_schema(
        operation_id="receivables_analysis_export",
        parameters=analysis_parameters(["customer", "item"]),
        responses=RESPONSES,
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        require_permission(request.user, company_id, "finance.export")
        with sales_analysis_report(request.user, company_id, raw) as (member, payload):
            return analysis_csv(
                request,
                member,
                payload,
                SalesAnalysisRead,
                party="customer",
                measure="invoiced",
                report="sales_analysis",
                slug="sales",
            )


class PurchaseAnalysisExport(CsvExportView):
    @extend_schema(
        operation_id="payables_analysis_export",
        parameters=analysis_parameters(["supplier", "item"]),
        responses=RESPONSES,
    )
    def get(self, request, company_id):
        raw = request.query_params.dict()
        require_permission(request.user, company_id, "finance.export")
        with purchase_analysis_report(request.user, company_id, raw) as (member, payload):
            return analysis_csv(
                request,
                member,
                payload,
                PurchaseAnalysisRead,
                party="supplier",
                measure="billed",
                report="purchase_analysis",
                slug="purchase",
            )
