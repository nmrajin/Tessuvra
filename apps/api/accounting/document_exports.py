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

from .api import JournalLineRead, JournalQuery, journal_list_rows, validate
from .models import JournalEntry, JournalLine
from .payables_api import PayableQuery, PayableRead, details, payable_list_rows
from .payables_api import authorize as authorize_payables
from .receivables_api import ReceivableQuery, ReceivableRead, receivable_list_rows
from .receivables_api import authorize as authorize_receivables
from .valuation import company_day

RESPONSES = {(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS}
SEARCH = OpenApiParameter("search", str)
STATUSES = [code for code, _ in JournalEntry._meta.get_field("status").choices]


def record(company, request, report, query, count):
    audit(
        company,
        request.user,
        "accounting.report_exported",
        company,
        report=report,
        filters={k: flag(v) if isinstance(v, bool) else str(v) for k, v in query.items()},
        rows=count,
    )


def blank(value):
    return "" if value is None else value


class JournalsExport(CsvExportView):
    @extend_schema(
        operation_id="journals_list_export",
        parameters=[SEARCH, OpenApiParameter("status", str, enum=STATUSES)],
        responses=RESPONSES,
    )
    def get(self, request, company_id):
        member = require_permission(request.user, company_id, "finance.read")
        require_permission(request.user, company_id, "finance.export")
        raw = request.query_params.dict()
        reject_page(raw)
        query = validate(JournalQuery, raw)
        journals = journal_list_rows(company_id, query)
        lines = (
            JournalLine.objects.filter(company_id=company_id, journal__in=journals.values("pk"))
            .select_related(
                "account",
                "journal__ledger",
                "journal__period",
                "journal__reverses",
                "journal__reversal_entry",
            )
            .order_by("-journal__created_at", "journal_id", "position")
        )
        lines = fetch_rows(lines, error=ReportExportLimit)
        body = []
        for line, read in zip(lines, JournalLineRead(lines, many=True).data, strict=True):
            journal = line.journal
            reversal = getattr(journal, "reversal_entry", None)
            body.append(
                [
                    blank(journal.number),
                    journal.entry_date.isoformat(),
                    journal.status,
                    journal.origin,
                    journal.period.code,
                    journal.ledger.currency,
                    journal.reference,
                    journal.description,
                    blank(journal.reverses.number if journal.reverses else None),
                    blank(reversal.number if reversal else None),
                    read["position"],
                    read["account_code"],
                    read["account_name"],
                    read["debit"],
                    read["credit"],
                    read["memo"],
                ]
            )
        record(member.company, request, "journals", query, len(lines))
        return csv_response(
            export_filename("journals", member.company, company_day(member.company)),
            [
                "Journal number",
                "Entry date",
                "Status",
                "Origin",
                "Period",
                "Currency",
                "Reference",
                "Description",
                "Reverses",
                "Reversed by",
                "Line",
                "Account code",
                "Account name",
                "Debit",
                "Credit",
                "Line memo",
            ],
            body,
        )


class SupplierDocumentsExport(CsvExportView):
    @extend_schema(
        operation_id="payables_list_export",
        parameters=[
            SEARCH,
            OpenApiParameter("kind", str),
            OpenApiParameter("bill_id", OpenApiTypes.UUID),
            OpenApiParameter("opening_id", OpenApiTypes.UUID),
        ],
        responses=RESPONSES,
    )
    def get(self, request, company_id):
        authorize_payables(request.user, company_id)
        member = require_permission(request.user, company_id, "payables.read")
        require_permission(request.user, company_id, "finance.export")
        raw = request.query_params.dict()
        reject_page(raw)
        query = validate(PayableQuery, raw)
        rows = payable_list_rows(company_id, query)
        ids = fetch_rows(rows.values_list("pk", flat=True), error=ReportExportLimit)
        data = PayableRead(details(rows.filter(pk__in=ids), company_id), many=True).data
        body = []
        for row in data:
            account = row["expense_account"] or {}
            bank = row["bank_account"] or {}
            service = row["service_account"] or {}
            body.append(
                [
                    row["entry_date"],
                    row["kind"],
                    row["number"],
                    row["supplier_name"],
                    row["reference"],
                    blank(row["receipt_number"]),
                    blank(account.get("code")),
                    blank(account.get("name")),
                    blank(bank.get("code")),
                    blank(service.get("code")),
                    row["currency"],
                    row["amount"],
                    row["accrual"],
                    row["service_cost"],
                    blank(row["outstanding"]),
                    blank(row["due_date"]),
                    flag(row["has_matches"]),
                    row["note"],
                    flag(row["reverses_id"]),
                    flag(row["reversal_id"]),
                ]
            )
        record(member.company, request, "supplier_documents", query, len(data))
        return csv_response(
            export_filename("supplier-documents", member.company, company_day(member.company)),
            [
                "Entry date",
                "Kind",
                "Number",
                "Supplier",
                "Reference",
                "Receipt",
                "Expense account code",
                "Expense account name",
                "Cash or bank account code",
                "Service credit account code",
                "Currency",
                "Amount",
                "Accrual",
                "Service cost",
                "Outstanding",
                "Due date",
                "Matched to receipts",
                "Note",
                "Reverses another entry",
                "Reversed",
            ],
            body,
        )


class CustomerDocumentsExport(CsvExportView):
    @extend_schema(
        operation_id="receivable_list_export",
        parameters=[
            SEARCH,
            OpenApiParameter("invoice_id", OpenApiTypes.UUID),
            OpenApiParameter("open_only", bool),
            OpenApiParameter("credit_only", bool),
        ],
        responses=RESPONSES,
    )
    def get(self, request, company_id):
        company = authorize_receivables(request.user, company_id)
        require_permission(request.user, company_id, "finance.export")
        raw = request.query_params.dict()
        reject_page(raw)
        query = validate(ReceivableQuery, raw)
        rows = fetch_rows(receivable_list_rows(company_id, query), error=ReportExportLimit)
        body = [
            [
                row["entry_date"],
                row["kind"],
                row["reference"],
                row["customer_name"],
                blank(row["fulfillment_number"]),
                blank(row["order_number"]),
                blank(row["due_date"]),
                blank((row["bank_account"] or {}).get("code")),
                blank((row["service_account"] or {}).get("code")),
                row["currency"],
                row["amount"],
                blank(row["outstanding"]),
                row["note"],
                flag(row["reverses_id"]),
                flag(row["reversal_id"]),
            ]
            for row in ReceivableRead(rows, many=True).data
        ]
        record(company, request, "customer_documents", query, len(rows))
        return csv_response(
            export_filename("customer-documents", company, company_day(company)),
            [
                "Entry date",
                "Kind",
                "Reference",
                "Customer",
                "Fulfillment",
                "Sales order",
                "Due date",
                "Cash or bank account code",
                "Service credit account code",
                "Currency",
                "Amount",
                "Outstanding",
                "Note",
                "Reverses another entry",
                "Reversed",
            ],
            body,
        )
