from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from foundation.csv_import import ImportIssue, csv_rows, csv_template
from masters.api import ERRORS

from .api import AccountRead, JournalRead, journal_response, validate
from .imports import (
    MAX_ACCOUNT_IMPORT,
    MAX_JOURNAL_IMPORT,
    import_accounts,
    import_journal,
    preview_accounts,
    preview_journal_lines,
)
from .models import Account


class AccountCsvRow(StrictInput, serializers.Serializer):
    code = serializers.CharField(max_length=32)
    name = serializers.CharField(max_length=160)
    kind = serializers.ChoiceField(choices=Account.Kind.choices)


class AccountCsvUpload(StrictInput, serializers.Serializer):
    file = serializers.FileField(max_length=255)


class AccountImportInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    rows = AccountCsvRow(many=True, min_length=1, max_length=MAX_ACCOUNT_IMPORT)


class AccountPreviewRow(serializers.Serializer):
    line = serializers.IntegerField()
    code = serializers.CharField(allow_blank=True)
    name = serializers.CharField(allow_blank=True)
    kind = serializers.CharField(allow_blank=True)
    errors = serializers.ListField(child=serializers.CharField())


class AccountCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    valid = serializers.BooleanField()
    accounts = AccountPreviewRow(many=True)
    issues = ImportIssue(many=True)


class AccountImportRead(serializers.Serializer):
    import_token = serializers.UUIDField()
    count = serializers.IntegerField()
    accounts = AccountRead(many=True)


class AccountCsv(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="accounts_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "finance.accounts")
        require_permission(request.user, company_id, "finance.read")
        return csv_template(AccountCsvRow, "tessuvra-chart-of-accounts-template.csv")

    @extend_schema(
        operation_id="accounts_csv_preview",
        request=AccountCsvUpload,
        responses={200: AccountCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "finance.accounts")
        upload = validate(AccountCsvUpload, request.data)
        count, rows, issues = csv_rows(upload["file"], AccountCsvRow, max_rows=MAX_ACCOUNT_IMPORT)
        accounts = preview_accounts(request.user, company_id, rows)
        issues.extend(
            {"line": row["line"], "message": message}
            for row in accounts
            for message in row["errors"]
        )
        result = {
            "rows": count,
            "valid": not issues,
            "accounts": accounts,
            "issues": sorted(issues, key=lambda issue: issue["line"]),
        }
        return Response(AccountCsvPreview(result).data)


class AccountImport(TenantAPIView):
    @extend_schema(
        operation_id="accounts_import",
        request=AccountImportInput,
        responses={201: AccountImportRead, 200: AccountImportRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "finance.accounts")
        data = validate(AccountImportInput, request.data)
        rows, created = import_accounts(
            request.user, company_id, data["client_token"], data["rows"]
        )
        result = {"import_token": data["client_token"], "count": len(rows), "accounts": rows}
        return Response(AccountImportRead(result).data, status=201 if created else 200)


class JournalCsvRow(StrictInput, serializers.Serializer):
    account_code = serializers.CharField(max_length=32)
    debit = serializers.CharField(max_length=40, required=False, allow_blank=True)
    credit = serializers.CharField(max_length=40, required=False, allow_blank=True)
    memo = serializers.CharField(max_length=500, required=False, allow_blank=True)


class JournalCsvUpload(StrictInput, serializers.Serializer):
    file = serializers.FileField(max_length=255)
    entry_date = serializers.DateField(required=False)
    description = serializers.CharField(max_length=1000, required=False)
    reference = serializers.CharField(max_length=160, required=False, allow_blank=True)


class JournalImportInput(StrictInput, serializers.Serializer):
    client_token = serializers.UUIDField()
    entry_date = serializers.DateField()
    description = serializers.CharField(max_length=1000)
    reference = serializers.CharField(max_length=160, allow_blank=True, default="")
    lines = JournalCsvRow(many=True, min_length=2, max_length=MAX_JOURNAL_IMPORT)


class JournalPreviewLine(serializers.Serializer):
    line = serializers.IntegerField()
    account_code = serializers.CharField(allow_blank=True)
    account_name = serializers.CharField(allow_blank=True)
    debit = serializers.CharField(allow_null=True)
    credit = serializers.CharField(allow_null=True)
    memo = serializers.CharField(allow_blank=True)
    errors = serializers.ListField(child=serializers.CharField())


class JournalCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    valid = serializers.BooleanField()
    balanced = serializers.BooleanField()
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    debit_total = serializers.CharField()
    credit_total = serializers.CharField()
    header_errors = serializers.ListField(child=serializers.CharField())
    lines = JournalPreviewLine(many=True)
    issues = ImportIssue(many=True)


class JournalCsv(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="journals_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "finance.draft")
        require_permission(request.user, company_id, "finance.read")
        return csv_template(JournalCsvRow, "tessuvra-journal-template.csv")

    @extend_schema(
        operation_id="journals_csv_preview",
        request=JournalCsvUpload,
        responses={200: JournalCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "finance.draft")
        upload = validate(JournalCsvUpload, request.data)
        count, rows, issues = csv_rows(upload["file"], JournalCsvRow, max_rows=MAX_JOURNAL_IMPORT)
        if count < 2:
            issues.append({"line": 1, "message": "A journal needs at least 2 lines."})
        summary = preview_journal_lines(request.user, company_id, upload, rows)
        issues.extend(
            {"line": row["line"], "message": message}
            for row in summary["lines"]
            for message in row["errors"]
        )
        issues.extend({"line": 0, "message": message} for message in summary["header_errors"])
        result = {
            "rows": count,
            "valid": not issues,
            **summary,
            "issues": sorted(issues, key=lambda issue: issue["line"]),
        }
        return Response(JournalCsvPreview(result).data)


class JournalImport(TenantAPIView):
    @extend_schema(
        operation_id="journals_import",
        request=JournalImportInput,
        responses={201: JournalRead, 200: JournalRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "finance.draft")
        data = validate(JournalImportInput, request.data)
        token = data.pop("client_token")
        lines = data.pop("lines")
        row, created = import_journal(request.user, company_id, token, data, lines)
        return journal_response(request, company_id, row, 201 if created else 200)
