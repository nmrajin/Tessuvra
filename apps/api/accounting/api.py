from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Case, DecimalField, Exists, F, OuterRef, Q, Sum, Value, When
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from foundation.access import permissions_for, require_permission
from foundation.api import StrictInput, TenantAPIView
from masters.api import ERRORS, page_schema

from .models import Account, AccountingPeriod, JournalEntry, JournalLine, LedgerSetup
from .services import (
    cancel_journal,
    ledger_for,
    period_close_items,
    post_journal,
    report_scope,
    reverse_journal,
    save_account,
    save_journal,
    save_period,
    save_setup,
    set_period_state,
)

MONEY = DecimalField(max_digits=38, decimal_places=4)


class SetupInput(StrictInput, serializers.Serializer):
    version = serializers.IntegerField(min_value=0)
    decimal_places = serializers.IntegerField(min_value=0, max_value=4)
    independent_posting = serializers.BooleanField()


class SetupRead(serializers.ModelSerializer):
    class Meta:
        model = LedgerSetup
        fields = ["id", "currency", "decimal_places", "independent_posting", "version"]
        read_only_fields = fields


class SetupEnvelope(serializers.Serializer):
    ledger = SetupRead(allow_null=True)
    company_date = serializers.DateField()


class AccountInput(StrictInput, serializers.Serializer):
    code = serializers.CharField(max_length=32)
    name = serializers.CharField(max_length=160)
    kind = serializers.ChoiceField(choices=Account.Kind.choices)
    is_active = serializers.BooleanField(default=True)


class AccountUpdate(AccountInput):
    version = serializers.IntegerField(min_value=1)
    is_active = serializers.BooleanField()


class AccountRead(serializers.ModelSerializer):
    class Meta:
        model = Account
        fields = ["id", "code", "name", "kind", "is_active", "version"]
        read_only_fields = fields


class PeriodInput(StrictInput, serializers.Serializer):
    code = serializers.CharField(max_length=32)
    name = serializers.CharField(max_length=160)
    starts_on = serializers.DateField()
    ends_on = serializers.DateField()


class PeriodUpdate(PeriodInput):
    version = serializers.IntegerField(min_value=1)


class PeriodRead(serializers.ModelSerializer):
    has_entries = serializers.BooleanField(read_only=True)

    class Meta:
        model = AccountingPeriod
        fields = [
            "id",
            "code",
            "name",
            "starts_on",
            "ends_on",
            "is_closed",
            "version",
            "has_entries",
        ]
        read_only_fields = fields


class PeriodDraftPreview(serializers.Serializer):
    id = serializers.UUIDField()
    entry_date = serializers.DateField()
    description = serializers.CharField()


class PeriodBankPreview(serializers.Serializer):
    id = serializers.UUIDField()
    reference = serializers.CharField()
    account_code = serializers.CharField(source="account.code")
    starts_on = serializers.DateField()
    ends_on = serializers.DateField()


class PeriodCloseReviewRead(serializers.Serializer):
    period = PeriodRead()
    can_close = serializers.BooleanField()
    draft_count = serializers.IntegerField()
    open_bank_count = serializers.IntegerField()
    drafts = PeriodDraftPreview(many=True)
    open_bank_statements = PeriodBankPreview(many=True)


class JournalVersionInput(StrictInput, serializers.Serializer):
    version = serializers.IntegerField(min_value=1)


class ReasonInput(JournalVersionInput):
    note = serializers.CharField(max_length=1000)


class PeriodStateInput(ReasonInput):
    is_closed = serializers.BooleanField()


class ReversalInput(ReasonInput):
    entry_date = serializers.DateField()


class JournalLineInput(StrictInput, serializers.Serializer):
    account_id = serializers.UUIDField()
    debit = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(0))
    credit = serializers.DecimalField(max_digits=24, decimal_places=4, min_value=Decimal(0))
    memo = serializers.CharField(max_length=500, allow_blank=True, default="")


class JournalInput(StrictInput, serializers.Serializer):
    entry_date = serializers.DateField()
    description = serializers.CharField(max_length=1000)
    reference = serializers.CharField(max_length=160, allow_blank=True, default="")
    lines = JournalLineInput(many=True, min_length=2, max_length=100)
    client_token = serializers.UUIDField()


class JournalUpdate(JournalInput):
    client_token = None
    version = serializers.IntegerField(min_value=1)


class JournalLineRead(serializers.ModelSerializer):
    account_id = serializers.UUIDField(read_only=True)
    account_code = serializers.SerializerMethodField()
    account_name = serializers.SerializerMethodField()

    def get_account_code(self, obj) -> str:
        return obj.snapshot.get("code", obj.account.code)

    def get_account_name(self, obj) -> str:
        return obj.snapshot.get("name", obj.account.name)

    class Meta:
        model = JournalLine
        fields = [
            "id",
            "position",
            "account_id",
            "account_code",
            "account_name",
            "debit",
            "credit",
            "memo",
        ]
        read_only_fields = fields


class JournalSummary(serializers.ModelSerializer):
    currency = serializers.CharField(source="ledger.currency", read_only=True)
    decimal_places = serializers.IntegerField(source="ledger.decimal_places", read_only=True)
    period_code = serializers.CharField(source="period.code", read_only=True)
    total_debit = serializers.DecimalField(
        source="debit_total", max_digits=38, decimal_places=4, read_only=True
    )
    total_credit = serializers.DecimalField(
        source="credit_total", max_digits=38, decimal_places=4, read_only=True
    )
    reversal_id = serializers.UUIDField(source="reversal_entry.id", read_only=True, allow_null=True)
    reversal_number = serializers.CharField(
        source="reversal_entry.number", read_only=True, allow_null=True
    )
    reverses_id = serializers.UUIDField(read_only=True, allow_null=True)
    reverses_number = serializers.CharField(
        source="reverses.number", read_only=True, allow_null=True
    )

    class Meta:
        model = JournalEntry
        fields = [
            "id",
            "number",
            "entry_date",
            "reference",
            "description",
            "status",
            "origin",
            "version",
            "period_code",
            "currency",
            "decimal_places",
            "total_debit",
            "total_credit",
            "reversal_id",
            "reversal_number",
            "reverses_id",
            "reverses_number",
        ]
        read_only_fields = fields


class JournalRead(JournalSummary):
    created_by = serializers.EmailField(source="created_by.email", read_only=True)
    updated_by = serializers.EmailField(source="updated_by.email", read_only=True)
    posted_by = serializers.EmailField(source="posted_by.email", read_only=True, allow_null=True)
    can_post = serializers.SerializerMethodField()
    is_balanced = serializers.SerializerMethodField()
    lines = JournalLineRead(many=True, read_only=True)

    def get_can_post(self, obj) -> bool:
        return (
            obj.origin == "manual"
            and obj.status == "draft"
            and not obj.reverses_id
            and "finance.post" in self.context.get("grants", set())
            and (
                not obj.independent_posting or str(self.context["actor"].pk) not in obj.preparer_ids
            )
        )

    def get_is_balanced(self, obj) -> bool:
        return obj.debit_total > 0 and obj.debit_total == obj.credit_total

    class Meta(JournalSummary.Meta):
        fields = [
            *JournalSummary.Meta.fields,
            "created_by",
            "updated_by",
            "posted_by",
            "posted_at",
            "created_at",
            "independent_posting",
            "is_balanced",
            "can_post",
            "cancellation_reason",
            "lines",
        ]
        read_only_fields = fields


class ListQuery(StrictInput, serializers.Serializer):
    page = serializers.IntegerField(min_value=1, required=False)
    search = serializers.CharField(max_length=100, allow_blank=True, required=False)


class AccountQuery(ListQuery):
    active = serializers.BooleanField(required=False)
    kind = serializers.ChoiceField(choices=Account.Kind.choices, required=False)


class JournalQuery(ListQuery):
    status = serializers.ChoiceField(
        choices=JournalEntry._meta.get_field("status").choices, required=False
    )


class TrialQuery(StrictInput, serializers.Serializer):
    as_of = serializers.DateField()
    page = serializers.IntegerField(min_value=1, required=False)


class TrialRow(AccountRead):
    debit_total = serializers.DecimalField(max_digits=38, decimal_places=4, read_only=True)
    credit_total = serializers.DecimalField(max_digits=38, decimal_places=4, read_only=True)
    balance_debit = serializers.DecimalField(max_digits=38, decimal_places=4, read_only=True)
    balance_credit = serializers.DecimalField(max_digits=38, decimal_places=4, read_only=True)

    class Meta(AccountRead.Meta):
        fields = [
            *AccountRead.Meta.fields,
            "debit_total",
            "credit_total",
            "balance_debit",
            "balance_credit",
        ]
        read_only_fields = fields


class TrialRead(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = TrialRow(many=True)
    currency = serializers.CharField()
    decimal_places = serializers.IntegerField()
    as_of = serializers.DateField()
    total_debits = serializers.DecimalField(max_digits=38, decimal_places=4)
    total_credits = serializers.DecimalField(max_digits=38, decimal_places=4)
    total_balance_debits = serializers.DecimalField(max_digits=38, decimal_places=4)
    total_balance_credits = serializers.DecimalField(max_digits=38, decimal_places=4)


def validate(cls, data):
    serializer = cls(data=data)
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


def page(request, rows, cls, context=None):
    paginator = PageNumberPagination()
    result = paginator.paginate_queryset(rows, request)
    return paginator.get_paginated_response(cls(result, many=True, context=context or {}).data)


def periods(company_id):
    return AccountingPeriod.objects.filter(company_id=company_id).annotate(
        has_entries=Exists(JournalEntry.objects.filter(period_id=OuterRef("pk")))
    )


def journals(company_id):
    return (
        JournalEntry.objects.filter(company_id=company_id)
        .select_related(
            "ledger",
            "period",
            "created_by",
            "updated_by",
            "posted_by",
            "reversal_entry",
            "reverses",
        )
        .annotate(
            debit_total=Sum("lines__debit", default=0, output_field=MONEY),
            credit_total=Sum("lines__credit", default=0, output_field=MONEY),
        )
        .order_by("-created_at", "id")
    )


def journal_response(request, company_id, row, status=200):
    member = require_permission(request.user, company_id, "finance.read")
    row = journals(company_id).prefetch_related("lines__account").get(pk=row.pk)
    return Response(
        JournalRead(row, context={"actor": request.user, "grants": permissions_for(member)}).data,
        status=status,
    )


class SetupView(TenantAPIView):
    @extend_schema(operation_id="ledger_setup_retrieve", responses={200: SetupEnvelope, **ERRORS})
    def get(self, request, company_id):
        member = require_permission(request.user, company_id, "finance.read")
        return Response(
            SetupEnvelope(
                {
                    "ledger": LedgerSetup.objects.filter(company_id=company_id).first(),
                    "company_date": timezone.now()
                    .astimezone(ZoneInfo(member.company.timezone))
                    .date(),
                }
            ).data
        )

    @extend_schema(
        operation_id="ledger_setup_save", request=SetupInput, responses={200: SetupRead, **ERRORS}
    )
    def put(self, request, company_id):
        require_permission(request.user, company_id, "finance.configure")
        values = validate(SetupInput, request.data)
        values["expected_version"] = values.pop("version")
        return Response(SetupRead(save_setup(request.user, company_id, **values)).data)


class AccountList(TenantAPIView):
    @extend_schema(
        operation_id="accounts_list",
        parameters=[AccountQuery],
        responses={200: page_schema("AccountPage", AccountRead), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "finance.read")
        query = validate(AccountQuery, request.query_params.dict())
        rows = Account.objects.filter(company_id=company_id)
        if "active" in query:
            rows = rows.filter(is_active=query["active"])
        if "kind" in query:
            rows = rows.filter(kind=query["kind"])
        if search := query.get("search"):
            rows = rows.filter(Q(code__icontains=search) | Q(name__icontains=search))
        return page(request, rows, AccountRead)

    @extend_schema(
        operation_id="accounts_create", request=AccountInput, responses={201: AccountRead, **ERRORS}
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "finance.accounts")
        row = save_account(request.user, company_id, validate(AccountInput, request.data))
        return Response(AccountRead(row).data, status=201)


class AccountDetail(TenantAPIView):
    @extend_schema(
        operation_id="accounts_update",
        request=AccountUpdate,
        responses={200: AccountRead, **ERRORS},
    )
    def put(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.accounts")
        values = validate(AccountUpdate, request.data)
        row = save_account(
            request.user, company_id, values_without_version(values), record_id, values["version"]
        )
        return Response(AccountRead(row).data)


def values_without_version(values):
    return {k: v for k, v in values.items() if k != "version"}


class PeriodList(TenantAPIView):
    @extend_schema(
        operation_id="accounting_periods_list",
        parameters=[ListQuery],
        responses={200: page_schema("PeriodPage", PeriodRead), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "finance.read")
        query = validate(ListQuery, request.query_params.dict())
        rows = periods(company_id)
        if search := query.get("search"):
            rows = rows.filter(Q(code__icontains=search) | Q(name__icontains=search))
        return page(request, rows, PeriodRead)

    @extend_schema(
        operation_id="accounting_periods_create",
        request=PeriodInput,
        responses={201: PeriodRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "finance.periods")
        row = save_period(request.user, company_id, validate(PeriodInput, request.data))
        return Response(PeriodRead(periods(company_id).get(pk=row.pk)).data, status=201)


class PeriodDetail(TenantAPIView):
    @extend_schema(
        operation_id="accounting_periods_update",
        request=PeriodUpdate,
        responses={200: PeriodRead, **ERRORS},
    )
    def put(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.periods")
        values = validate(PeriodUpdate, request.data)
        row = save_period(
            request.user, company_id, values_without_version(values), record_id, values["version"]
        )
        return Response(PeriodRead(periods(company_id).get(pk=row.pk)).data)


class PeriodState(TenantAPIView):
    @extend_schema(
        operation_id="accounting_periods_state",
        request=PeriodStateInput,
        responses={200: PeriodRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.periods")
        values = validate(PeriodStateInput, request.data)
        values["expected_version"] = values.pop("version")
        row = set_period_state(request.user, company_id, record_id, **values)
        return Response(PeriodRead(periods(company_id).get(pk=row.pk)).data)


class PeriodCloseReview(TenantAPIView):
    @extend_schema(
        operation_id="accounting_periods_close_review",
        responses={200: PeriodCloseReviewRead, **ERRORS},
    )
    def get(self, request, company_id, record_id):
        with report_scope(request.user, company_id):
            period = get_object_or_404(periods(company_id), pk=record_id)
            drafts, statements = period_close_items(period)
            draft_count, open_bank_count = drafts.count(), statements.count()
            return Response(
                PeriodCloseReviewRead(
                    {
                        "period": period,
                        "can_close": not (period.is_closed or draft_count or open_bank_count),
                        "draft_count": draft_count,
                        "open_bank_count": open_bank_count,
                        "drafts": drafts.order_by("entry_date", "id")[:5],
                        "open_bank_statements": statements.select_related("account").order_by(
                            "starts_on", "id"
                        )[:5],
                    }
                ).data
            )


def journal_list_rows(company_id, query):
    """Shared by the JSON list and its CSV export so the two cannot drift."""
    rows = JournalEntry.objects.filter(company_id=company_id).order_by("-created_at", "id")
    if "status" in query:
        rows = rows.filter(status=query["status"])
    if search := query.get("search"):
        rows = rows.filter(
            Q(number__icontains=search)
            | Q(description__icontains=search)
            | Q(reference__icontains=search)
        )
    return rows


class JournalList(TenantAPIView):
    @extend_schema(
        operation_id="journals_list",
        parameters=[JournalQuery],
        responses={200: page_schema("JournalPage", JournalSummary), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "finance.read")
        query = validate(JournalQuery, request.query_params.dict())
        rows = journal_list_rows(company_id, query)
        paginator = PageNumberPagination()
        ids = list(paginator.paginate_queryset(rows.values_list("pk", flat=True), request))
        indexed = {row.pk: row for row in journals(company_id).filter(pk__in=ids)}
        return paginator.get_paginated_response(
            JournalSummary([indexed[pk] for pk in ids], many=True).data
        )

    @extend_schema(
        operation_id="journals_create",
        request=JournalInput,
        responses={201: JournalRead, 200: JournalRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "finance.draft")
        values = validate(JournalInput, request.data)
        token = values.pop("client_token")
        row, created = save_journal(request.user, company_id, values, client_token=token)
        return journal_response(request, company_id, row, 201 if created else 200)


class JournalDetail(TenantAPIView):
    @extend_schema(operation_id="journals_retrieve", responses={200: JournalRead, **ERRORS})
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.read")
        return journal_response(
            request,
            company_id,
            get_object_or_404(JournalEntry.objects, company_id=company_id, pk=record_id),
        )

    @extend_schema(
        operation_id="journals_update",
        request=JournalUpdate,
        responses={200: JournalRead, **ERRORS},
    )
    def put(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.draft")
        values = validate(JournalUpdate, request.data)
        v = values.pop("version")
        row, _ = save_journal(request.user, company_id, values, record_id, v)
        return journal_response(request, company_id, row)


class JournalPost(TenantAPIView):
    @extend_schema(
        operation_id="journals_post",
        request=JournalVersionInput,
        responses={200: JournalRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.post")
        row, _ = post_journal(
            request.user,
            company_id,
            record_id,
            validate(JournalVersionInput, request.data)["version"],
        )
        return journal_response(request, company_id, row)


class JournalCancel(TenantAPIView):
    @extend_schema(
        operation_id="journals_cancel", request=ReasonInput, responses={200: JournalRead, **ERRORS}
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.draft")
        values = validate(ReasonInput, request.data)
        row = cancel_journal(request.user, company_id, record_id, values["version"], values["note"])
        return journal_response(request, company_id, row)


class JournalReverse(TenantAPIView):
    @extend_schema(
        operation_id="journals_reverse",
        request=ReversalInput,
        responses={201: JournalRead, 200: JournalRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "finance.reverse")
        values = validate(ReversalInput, request.data)
        row, created = reverse_journal(
            request.user,
            company_id,
            record_id,
            values["version"],
            values["entry_date"],
            values["note"],
        )
        return journal_response(request, company_id, row, 201 if created else 200)


def trial_report(member, company_id, raw):
    """Shared by the JSON report and its CSV export so the two cannot drift."""
    ledger = ledger_for(member.company)
    query = validate(TrialQuery, raw)
    posted = Q(
        journal_lines__journal__status="posted",
        journal_lines__journal__entry_date__lte=query["as_of"],
    )
    rows = (
        Account.objects.filter(company_id=company_id)
        .annotate(
            debit_total=Sum("journal_lines__debit", filter=posted, default=0, output_field=MONEY),
            credit_total=Sum("journal_lines__credit", filter=posted, default=0, output_field=MONEY),
        )
        .annotate(net=F("debit_total") - F("credit_total"))
        .annotate(
            balance_debit=Case(
                When(net__gt=0, then=F("net")),
                default=Value(Decimal(0)),
                output_field=MONEY,
            ),
            balance_credit=Case(
                When(net__lt=0, then=-F("net")),
                default=Value(Decimal(0)),
                output_field=MONEY,
            ),
        )
    )
    rows = rows.order_by("code", "id")
    totals = rows.aggregate(
        total_debits=Sum("debit_total", default=0),
        total_credits=Sum("credit_total", default=0),
        total_balance_debits=Sum("balance_debit", default=0),
        total_balance_credits=Sum("balance_credit", default=0),
    )
    meta = {
        "as_of": query["as_of"],
        "currency": ledger.currency,
        "decimal_places": ledger.decimal_places,
        **totals,
    }
    return rows, meta


class TrialBalance(TenantAPIView):
    @extend_schema(
        operation_id="trial_balance", parameters=[TrialQuery], responses={200: TrialRead, **ERRORS}
    )
    def get(self, request, company_id):
        with report_scope(request.user, company_id) as member:
            rows, meta = trial_report(member, company_id, request.query_params.dict())
            paginator = PageNumberPagination()
            result = paginator.paginate_queryset(rows, request)
            content = {
                "count": paginator.page.paginator.count,
                "next": paginator.get_next_link(),
                "previous": paginator.get_previous_link(),
                "results": result,
                **meta,
            }
            return Response(TrialRead(content).data)
