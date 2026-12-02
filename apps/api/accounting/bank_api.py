from decimal import localcontext

from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from foundation.csv_import import ImportIssue, csv_rows, csv_template
from masters.api import ERRORS, page_schema

from .api import AccountRead, ListQuery, validate
from .banking import (
    GRANT,
    MAX_GROUP,
    MAX_LINES,
    MAX_SPLIT,
    MIN_GROUP,
    MIN_SPLIT,
    balances,
    candidates,
    clear_group,
    clear_split,
    import_statement,
    match_exact,
    match_group,
    match_line,
    match_split,
    normalized_movement,
    resolve,
    statement_dates,
    statements,
)
from .models import BankStatement, BankStatementLine, JournalLine
from .services import enabled, ledger_for, report_scope
from .valuation import company_day


class BankMovementInput(StrictInput, serializers.Serializer):
    entry_date = serializers.DateField()
    reference = serializers.CharField(max_length=160)
    amount = serializers.DecimalField(max_digits=24, decimal_places=4)


class BankStatementInput(StrictInput, serializers.Serializer):
    account_id = serializers.UUIDField()
    client_token = serializers.UUIDField()
    reference = serializers.CharField(max_length=100)
    starts_on = serializers.DateField()
    ends_on = serializers.DateField()
    opening_balance = serializers.DecimalField(max_digits=24, decimal_places=4)
    closing_balance = serializers.DecimalField(max_digits=24, decimal_places=4)
    lines = BankMovementInput(many=True, max_length=MAX_LINES)


class BankCsvUpload(StrictInput, serializers.Serializer):
    file = serializers.FileField(max_length=255)
    starts_on = serializers.DateField()
    ends_on = serializers.DateField()


class BankCsvPreview(serializers.Serializer):
    rows = serializers.IntegerField()
    lines = BankMovementInput(many=True)
    issues = ImportIssue(many=True)
    net_movement = serializers.DecimalField(max_digits=38, decimal_places=4, allow_null=True)


class BankStatementRead(serializers.ModelSerializer):
    account = AccountRead(read_only=True)
    matched_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = BankStatement
        fields = [
            "id",
            "account",
            "reference",
            "starts_on",
            "ends_on",
            "opening_balance",
            "closing_balance",
            "line_count",
            "matched_count",
            "status",
            "resolved_at",
            "void_reason",
        ]
        read_only_fields = fields


class BankStatementDetailRead(serializers.Serializer):
    statement = BankStatementRead()
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    posting_date = serializers.DateField()
    book_balance = serializers.DecimalField(max_digits=38, decimal_places=4, allow_null=True)
    outstanding = serializers.DecimalField(max_digits=38, decimal_places=4, allow_null=True)
    difference = serializers.DecimalField(max_digits=38, decimal_places=4, allow_null=True)


class BankGroupMatchRead(serializers.Serializer):
    journal_line_id = serializers.UUIDField()
    journal_id = serializers.UUIDField()
    journal_number = serializers.CharField()
    entry_date = serializers.DateField()
    amount = serializers.DecimalField(max_digits=38, decimal_places=4)


class BankSplitMatchRead(serializers.Serializer):
    journal_line_id = serializers.UUIDField()
    journal_id = serializers.UUIDField()
    journal_number = serializers.CharField()
    entry_date = serializers.DateField()
    amount = serializers.DecimalField(max_digits=38, decimal_places=4)
    line_count = serializers.IntegerField()


class BankLineRead(serializers.ModelSerializer):
    match_kind = serializers.SerializerMethodField()
    group_matches = serializers.SerializerMethodField()
    split_match = serializers.SerializerMethodField()
    journal_line_id = serializers.UUIDField(read_only=True, allow_null=True)
    journal_id = serializers.UUIDField(
        source="journal_line.journal_id", allow_null=True, read_only=True
    )
    journal_number = serializers.CharField(
        source="journal_line.journal.number", allow_null=True, read_only=True
    )

    class Meta:
        model = BankStatementLine
        fields = [
            "id",
            "position",
            "entry_date",
            "reference",
            "amount",
            "version",
            "journal_line_id",
            "journal_id",
            "journal_number",
            "match_kind",
            "group_matches",
            "split_match",
        ]
        read_only_fields = fields

    @staticmethod
    def split_row(obj):
        """The single match row when this bank line shares its ledger line with other lines."""
        rows = obj.group_matches.all()
        if len(rows) == 1 and len(rows[0].journal_line.statement_group_matches.all()) > 1:
            return rows[0]
        return None

    @extend_schema_field(serializers.ChoiceField(choices=["none", "single", "group", "split"]))
    def get_match_kind(self, obj):
        if obj.journal_line_id:
            return "single"
        if self.split_row(obj):
            return "split"
        return "group" if obj.group_matches.all() else "none"

    @extend_schema_field(BankSplitMatchRead(allow_null=True))
    def get_split_match(self, obj):
        row = self.split_row(obj)
        if row is None:
            return None
        entry = row.journal_line
        return BankSplitMatchRead(
            {
                "journal_line_id": entry.pk,
                "journal_id": entry.journal_id,
                "journal_number": entry.journal.number,
                "entry_date": entry.journal.entry_date,
                "amount": entry.debit - entry.credit,
                "line_count": len(entry.statement_group_matches.all()),
            }
        ).data

    @extend_schema_field(BankGroupMatchRead(many=True))
    def get_group_matches(self, obj):
        if self.split_row(obj):
            return []
        rows = sorted(
            obj.group_matches.all(),
            key=lambda row: (
                row.journal_line.journal.entry_date,
                row.journal_line.journal.number,
                row.journal_line.position,
            ),
        )
        return BankGroupMatchRead(
            [
                {
                    "journal_line_id": row.journal_line_id,
                    "journal_id": row.journal_line.journal_id,
                    "journal_number": row.journal_line.journal.number,
                    "entry_date": row.journal_line.journal.entry_date,
                    "amount": row.journal_line.debit - row.journal_line.credit,
                }
                for row in rows
            ],
            many=True,
        ).data


class BankCandidateRead(serializers.ModelSerializer):
    journal_id = serializers.UUIDField(read_only=True)
    number = serializers.CharField(source="journal.number", read_only=True)
    reference = serializers.CharField(source="journal.reference", read_only=True)
    description = serializers.CharField(source="journal.description", read_only=True)
    entry_date = serializers.DateField(source="journal.entry_date", read_only=True)

    class Meta:
        model = JournalLine
        fields = [
            "id",
            "journal_id",
            "number",
            "reference",
            "description",
            "entry_date",
            "position",
            "memo",
        ]
        read_only_fields = fields


class BankMatchInput(StrictInput, serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)
    journal_line_id = serializers.UUIDField(allow_null=True)


class BankGroupInput(StrictInput, serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)
    journal_line_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=MIN_GROUP, max_length=MAX_GROUP
    )


class BankGroupClearInput(StrictInput, serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)


class BankSplitLineInput(StrictInput, serializers.Serializer):
    line_id = serializers.UUIDField()
    expected_version = serializers.IntegerField(min_value=1)


class BankSplitInput(StrictInput, serializers.Serializer):
    journal_line_id = serializers.UUIDField()
    lines = BankSplitLineInput(many=True, min_length=MIN_SPLIT, max_length=MAX_SPLIT)


class BankExactMatchRead(serializers.Serializer):
    matched = serializers.IntegerField()
    remaining = serializers.IntegerField()


class BankResolveInput(StrictInput, serializers.Serializer):
    action = serializers.ChoiceField(choices=["close", "void"])
    reason = serializers.CharField(max_length=1000, allow_blank=True, default="")

    def validate(self, attrs):
        if bool(attrs["reason"].strip()) != (attrs["action"] == "void"):
            raise serializers.ValidationError("Enter a reason when voiding the statement.")
        return attrs


def paginate(request, rows, serializer):
    pager = PageNumberPagination()
    page = pager.paginate_queryset(rows, request)
    return pager.get_paginated_response(serializer(page, many=True).data)


def statement_rows(company_id):
    return (
        statements(company_id)
        .select_related("account")
        .annotate(
            matched_count=Count(
                "lines",
                filter=Q(lines__journal_line__isnull=False) | Q(lines__group_matches__isnull=False),
                distinct=True,
            )
        )
        .order_by("-ends_on", "id")
    )


def statement_read(company_id, record_id):
    row = get_object_or_404(statement_rows(company_id), pk=record_id)
    return BankStatementRead(row).data


class BankStatementList(TenantAPIView):
    @extend_schema(
        operation_id="bank_statement_list",
        parameters=[ListQuery],
        responses={200: page_schema("BankStatementPage", BankStatementRead), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "finance.read")
        query = validate(ListQuery, request.query_params.dict())
        rows = statement_rows(company_id)
        if search := query.get("search"):
            rows = rows.filter(
                Q(reference__icontains=search)
                | Q(account__name__icontains=search)
                | Q(account__code__icontains=search)
            )
        return paginate(request, rows, BankStatementRead)

    @extend_schema(
        operation_id="bank_statement_import",
        request=BankStatementInput,
        responses={200: BankStatementRead, 201: BankStatementRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "finance.read")
        row, created = import_statement(
            request.user, company_id, **validate(BankStatementInput, request.data)
        )
        return Response(statement_read(company_id, row.pk), status=201 if created else 200)


class BankStatementCsv(TenantAPIView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="bank_statement_csv_template",
        responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "finance.read")
        require_permission(request.user, company_id, GRANT)
        return csv_template(BankMovementInput, "tessuvra-bank-statement-template.csv")

    @extend_schema(
        operation_id="bank_statement_csv_preview",
        request=BankCsvUpload,
        responses={200: BankCsvPreview, 415: ERRORS[400], **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "finance.read")
        require_permission(request.user, company_id, GRANT)
        upload = validate(BankCsvUpload, request.data)
        count, rows, issues = csv_rows(upload["file"], BankMovementInput, max_rows=MAX_LINES)
        with report_scope(request.user, company_id) as member, localcontext() as context:
            require_permission(request.user, company_id, GRANT)
            company = member.company
            enabled(company)
            date_range = statement_dates(company, upload["starts_on"], upload["ends_on"])
            precision = ledger_for(company).decimal_places
            context.prec = 48
            lines = []
            for line, data in rows:
                try:
                    lines.append(normalized_movement(data, precision, *date_range))
                except ValidationError as error:
                    issues.extend({"line": line, "message": message} for message in error.messages)
            result = {
                "rows": count,
                "lines": [] if issues else lines,
                "issues": sorted(issues, key=lambda issue: issue["line"]),
                "net_movement": None if issues else sum(row["amount"] for row in lines),
            }
            return Response(BankCsvPreview(result).data)


class BankStatementDetail(TenantAPIView):
    @extend_schema(
        operation_id="bank_statement_detail", responses={200: BankStatementDetailRead, **ERRORS}
    )
    def get(self, request, company_id, record_id):
        with report_scope(request.user, company_id) as member, localcontext() as context:
            context.prec = 48
            row = get_object_or_404(statement_rows(company_id), pk=record_id)
            ledger = ledger_for(member.company)
            book, outstanding = balances(row)
            data = {
                "statement": row,
                "currency": ledger.currency,
                "decimal_places": ledger.decimal_places,
                "posting_date": company_day(member.company),
                "book_balance": book,
                "outstanding": outstanding,
                "difference": book - outstanding - row.closing_balance
                if book is not None
                else None,
            }
            return Response(BankStatementDetailRead(data).data)


class BankStatementMatchExact(TenantAPIView):
    @extend_schema(
        operation_id="bank_statement_match_exact",
        request=None,
        responses={200: BankExactMatchRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.read")
        result = match_exact(request.user, company_id, record_id)
        return Response(BankExactMatchRead(result).data)


class BankStatementResolve(TenantAPIView):
    @extend_schema(
        operation_id="bank_statement_resolve",
        request=BankResolveInput,
        responses={200: BankStatementRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.read")
        fields = validate(BankResolveInput, request.data)
        reason = fields["reason"] if fields["action"] == "void" else None
        row = resolve(request.user, company_id, record_id, void_reason=reason)
        return Response(statement_read(company_id, row.pk))


class BankLines(TenantAPIView):
    @extend_schema(
        operation_id="bank_statement_lines",
        parameters=[ListQuery],
        responses={200: page_schema("BankLinePage", BankLineRead), **ERRORS},
    )
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.read")
        query = validate(ListQuery, request.query_params.dict())
        statement = get_object_or_404(statements(company_id), pk=record_id)
        lines = statement.lines.select_related("journal_line__journal").prefetch_related(
            "group_matches__journal_line__journal",
            "group_matches__journal_line__statement_group_matches",
        )
        if search := query.get("search"):
            lines = lines.filter(reference__icontains=search)
        return paginate(request, lines, BankLineRead)


class BankMatch(TenantAPIView):
    @extend_schema(
        operation_id="bank_match_candidates",
        parameters=[ListQuery],
        responses={200: page_schema("BankCandidatePage", BankCandidateRead), **ERRORS},
    )
    def get(self, request, company_id, record_id, line_id):
        require_permission(request.user, company_id, "finance.read")
        query = validate(ListQuery, request.query_params.dict())
        statement = get_object_or_404(statements(company_id), pk=record_id)
        line = get_object_or_404(statement.lines, pk=line_id)
        rows = candidates(line) if statement.status == "open" else JournalLine.objects.none()
        if search := query.get("search"):
            rows = rows.filter(
                Q(journal__number__icontains=search)
                | Q(journal__reference__icontains=search)
                | Q(journal__description__icontains=search)
            )
        return paginate(request, rows, BankCandidateRead)

    @extend_schema(
        operation_id="bank_set_match",
        request=BankMatchInput,
        responses={200: BankLineRead, **ERRORS},
    )
    def post(self, request, company_id, record_id, line_id):
        require_permission(request.user, company_id, "finance.read")
        row = match_line(
            request.user, company_id, record_id, line_id, **validate(BankMatchInput, request.data)
        )
        return Response(BankLineRead(row).data)


class BankGroupMatch(TenantAPIView):
    @extend_schema(
        operation_id="bank_statement_group_match",
        request=BankGroupInput,
        responses={200: BankLineRead, **ERRORS},
    )
    def post(self, request, company_id, record_id, line_id):
        require_permission(request.user, company_id, "finance.read")
        row = match_group(
            request.user, company_id, record_id, line_id, **validate(BankGroupInput, request.data)
        )
        return Response(BankLineRead(row).data)


class BankGroupClear(TenantAPIView):
    @extend_schema(
        operation_id="bank_statement_group_clear",
        request=BankGroupClearInput,
        responses={200: BankLineRead, **ERRORS},
    )
    def post(self, request, company_id, record_id, line_id):
        require_permission(request.user, company_id, "finance.read")
        row = clear_group(
            request.user,
            company_id,
            record_id,
            line_id,
            **validate(BankGroupClearInput, request.data),
        )
        return Response(BankLineRead(row).data)


def split_response(rows):
    lines = (
        BankStatementLine.objects.filter(pk__in=[row.pk for row in rows])
        .select_related("journal_line__journal")
        .prefetch_related(
            "group_matches__journal_line__journal",
            "group_matches__journal_line__statement_group_matches",
        )
    )
    return Response(BankLineRead(lines, many=True).data)


class BankSplitMatch(TenantAPIView):
    @extend_schema(
        operation_id="bank_statement_split_match",
        request=BankSplitInput,
        responses={200: BankLineRead(many=True), **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.read")
        fields = validate(BankSplitInput, request.data)
        rows = match_split(
            request.user, company_id, record_id, fields["journal_line_id"], lines=fields["lines"]
        )
        return split_response(rows)


class BankSplitClear(TenantAPIView):
    @extend_schema(
        operation_id="bank_statement_split_clear",
        request=BankSplitInput,
        responses={200: BankLineRead(many=True), **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.read")
        fields = validate(BankSplitInput, request.data)
        rows = clear_split(
            request.user, company_id, record_id, fields["journal_line_id"], lines=fields["lines"]
        )
        return split_response(rows)
