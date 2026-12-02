from django import forms
from django.contrib import admin
from django.utils.html import format_html

from foundation.admin import CompanyScopedAdmin, tenant_redirect

from .models import (
    Account,
    AccountingPeriod,
    BankStatement,
    JournalEntry,
    LedgerSetup,
    PayableEntry,
    PayableOpening,
    PayableSetup,
    ReceivableEntry,
    ReceivableOpening,
    ReceivableSetup,
    StockValuationSetup,
)
from .payables import ACCOUNT_KINDS, configure
from .receivables import ACCOUNT_KINDS as CUSTOMER_ACCOUNT_KINDS
from .receivables import configure as configure_customer_accounts
from .services import save_account, save_period, save_setup, set_period_state


class VersionForm(forms.ModelForm):
    expected_version = forms.IntegerField(min_value=0, required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["expected_version"] = (
            0 if self.instance._state.adding else self.instance.version
        )
        self.fields["expected_version"].required = not self.instance._state.adding


class WritableAdmin(CompanyScopedAdmin):
    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_view_permission(request, obj)

    def response_change(self, request, obj):
        return tenant_redirect(super().response_change(request, obj), request)


class SetupForm(VersionForm):
    class Meta:
        model = LedgerSetup
        fields = ["company", "decimal_places", "independent_posting", "expected_version"]


@admin.register(LedgerSetup)
class LedgerAdmin(WritableAdmin):
    form = SetupForm
    action_permission = "finance.configure"
    list_display = ["company", "currency", "decimal_places", "independent_posting", "version"]

    def get_readonly_fields(self, request, obj=None):
        return ["company", "currency", "decimal_places"] if obj else ["currency"]

    def save_model(self, request, obj, form, change):
        row = save_setup(
            request.user,
            obj.company_id,
            form.cleaned_data.get("expected_version") or 0,
            obj.decimal_places,
            obj.independent_posting,
        )
        obj.__dict__.update(row.__dict__)


class AccountForm(VersionForm):
    class Meta:
        model = Account
        fields = ["company", "code", "name", "kind", "is_active", "expected_version"]


@admin.register(Account)
class ChartAdmin(WritableAdmin):
    form = AccountForm
    action_permission = "finance.accounts"
    list_display = ["code", "name", "kind", "company", "is_active", "version"]
    search_fields = ["code", "name"]

    def get_readonly_fields(self, request, obj=None):
        return ["company", "code", "kind"] if obj else []

    def save_model(self, request, obj, form, change):
        row = save_account(
            request.user,
            obj.company_id,
            {field: getattr(obj, field) for field in ["code", "name", "kind", "is_active"]},
            obj.pk if change else None,
            form.cleaned_data.get("expected_version"),
        )
        obj.__dict__.update(row.__dict__)


class PeriodForm(VersionForm):
    state_reason = forms.CharField(
        max_length=1000, required=False, help_text="Required when closing or reopening a period."
    )

    class Meta:
        model = AccountingPeriod
        fields = [
            "company",
            "code",
            "name",
            "starts_on",
            "ends_on",
            "is_closed",
            "expected_version",
            "state_reason",
        ]


@admin.register(AccountingPeriod)
class PeriodAdmin(WritableAdmin):
    form = PeriodForm
    action_permission = "finance.periods"
    list_display = ["code", "company", "starts_on", "ends_on", "is_closed", "version"]

    def get_readonly_fields(self, request, obj=None):
        if not obj:
            return []
        return ["company", "code"] + (
            ["starts_on", "ends_on"] if JournalEntry.objects.filter(period=obj).exists() else []
        )

    def save_model(self, request, obj, form, change):
        wanted = obj.is_closed
        row = save_period(
            request.user,
            obj.company_id,
            {field: getattr(obj, field) for field in ["code", "name", "starts_on", "ends_on"]},
            obj.pk if change else None,
            form.cleaned_data.get("expected_version"),
        )
        if row.is_closed != wanted:
            row = set_period_state(
                request.user,
                obj.company_id,
                row.pk,
                row.version,
                wanted,
                form.cleaned_data["state_reason"],
            )
        obj.__dict__.update(row.__dict__)


@admin.register(JournalEntry)
class JournalAdmin(CompanyScopedAdmin):
    action_permission = "finance.read"
    list_display = ["number", "company", "entry_date", "description", "status"]
    search_fields = ["number", "description", "reference"]

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields] + ["workspace"]

    @admin.display(description="Journal workspace")
    def workspace(self, obj):
        return format_html(
            '<a href="/tenants/{}/companies/{}/journals/{}">Open journal</a>',
            obj.tenant_id,
            obj.company_id,
            obj.pk,
        )


@admin.register(BankStatement)
class BankStatementAdmin(CompanyScopedAdmin):
    action_permission = "finance.read"
    list_display = ["reference", "company", "account", "ends_on", "status"]
    search_fields = ["reference", "account__code"]
    fields = [
        "reference",
        "company",
        "account",
        "starts_on",
        "ends_on",
        "opening_balance",
        "closing_balance",
        "line_count",
        "status",
        "resolved_by",
        "resolved_at",
        "void_reason",
        "book_balance",
        "outstanding",
        "workspace",
    ]
    readonly_fields = fields

    @admin.display(description="Reconciliation workspace")
    def workspace(self, obj):
        return format_html(
            '<a href="/tenants/{}/companies/{}/bank-reconciliation?statement={}">'
            "Open statement</a>",
            obj.tenant_id,
            obj.company_id,
            obj.pk,
        )


class ValuationForm(forms.ModelForm):
    class Meta:
        model = StockValuationSetup
        fields = [
            "company",
            "inventory_account",
            "clearing_account",
            "issue_account",
            "variance_account",
        ]


@admin.register(StockValuationSetup)
class ValuationAdmin(WritableAdmin):
    form = ValuationForm
    action_permission = "finance.configure"
    list_display = ["company", "created_at"]

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields] if obj else []

    def save_model(self, request, obj, form, change):
        from .valuation import ACCOUNT_KINDS, activate

        row, _ = activate(
            request.user,
            obj.company_id,
            {f"{key}_id": getattr(obj, f"{key}_id") for key in ACCOUNT_KINDS},
        )
        obj.__dict__.update(row.__dict__)


@admin.register(PayableSetup)
class PayableSetupAdmin(WritableAdmin):
    action_permission = "finance.configure"
    fields = ("company", "payable_account", "service_account", "variance_account", "bank_account")
    list_display = fields

    def get_readonly_fields(self, request, obj=None):
        return self.fields if obj else ()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name in ACCOUNT_KINDS:
            kwargs["queryset"] = Account.objects.filter(
                company_id__in=self.company_ids(request),
                kind=ACCOUNT_KINDS[db_field.name],
                is_active=True,
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        setup, _ = configure(
            request.user,
            obj.company_id,
            {f"{field}_id": getattr(obj, f"{field}_id") for field in ACCOUNT_KINDS},
        )
        obj.__dict__.update(setup.__dict__)


class SubledgerEntryAdmin(CompanyScopedAdmin):
    def company_ids(self, request):
        from foundation.access import permissions_for
        from foundation.models import Membership

        allowed = [
            row.company_id
            for row in Membership.objects.filter(
                user=request.user, company_id__in=super().company_ids(request), is_active=True
            ).select_related("custom_role")
            if "finance.read" in permissions_for(row)
        ]
        return Membership.objects.filter(
            user=request.user, company_id__in=allowed, is_active=True
        ).values_list("company_id", flat=True)

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]


@admin.register(PayableEntry)
class PayableEntryAdmin(SubledgerEntryAdmin):
    action_permission = "payables.read"
    list_display = ("reference", "kind", "supplier_name", "amount", "created_at")
    search_fields = ("reference", "supplier_name")


@admin.register(PayableOpening)
class PayableOpeningAdmin(SubledgerEntryAdmin):
    action_permission = "payables.read"
    list_display = (
        "company",
        "reference",
        "entry_date",
        "invoice_count",
        "credit_count",
        "control_total",
    )
    search_fields = ("reference",)
    fields = (
        "company",
        "setup",
        "reference",
        "entry_date",
        "offset_account",
        "invoice_count",
        "credit_count",
        "control_total",
        "created_by",
        "created_at",
    )


@admin.register(ReceivableOpening)
class ReceivableOpeningAdmin(SubledgerEntryAdmin):
    action_permission = "receivables.read"
    list_display = (
        "company",
        "reference",
        "entry_date",
        "invoice_count",
        "credit_count",
        "control_total",
    )
    search_fields = ("reference",)
    fields = (
        "company",
        "setup",
        "reference",
        "entry_date",
        "offset_account",
        "invoice_count",
        "credit_count",
        "control_total",
        "created_by",
        "created_at",
    )


@admin.register(ReceivableSetup)
class ReceivableSetupAdmin(WritableAdmin):
    action_permission = "finance.configure"
    fields = ("company", "receivable_account", "revenue_account", "bank_account")
    list_display = fields

    def get_readonly_fields(self, request, obj=None):
        return self.fields if obj else ()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name in CUSTOMER_ACCOUNT_KINDS:
            kwargs["queryset"] = Account.objects.filter(
                company_id__in=self.company_ids(request),
                kind=CUSTOMER_ACCOUNT_KINDS[db_field.name],
                is_active=True,
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        setup, _ = configure_customer_accounts(
            request.user,
            obj.company_id,
            {f"{field}_id": getattr(obj, f"{field}_id") for field in CUSTOMER_ACCOUNT_KINDS},
        )
        obj.__dict__.update(setup.__dict__)


@admin.register(ReceivableEntry)
class ReceivableEntryAdmin(SubledgerEntryAdmin):
    action_permission = "receivables.read"
    list_display = ("reference", "kind", "amount", "created_at")
    search_fields = (
        "reference",
        "customer_name",
        "fulfillment__number",
        "fulfillment__order__number",
    )
