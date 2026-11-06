import uuid

from django.db import models
from django.db.models import Q

from foundation.models import Company, TenantOwned, User


class LedgerSetup(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.OneToOneField(Company, on_delete=models.PROTECT)
    currency = models.CharField(max_length=3)
    decimal_places = models.PositiveSmallIntegerField(default=2)
    independent_posting = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1)
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="ledger_setup_scope"),
            models.CheckConstraint(condition=Q(decimal_places__lte=4), name="ledger_precision"),
        ]


class Account(TenantOwned):
    class Kind(models.TextChoices):
        ASSET = "asset", "Asset"
        LIABILITY = "liability", "Liability"
        EQUITY = "equity", "Equity"
        INCOME = "income", "Income"
        EXPENSE = "expense", "Expense"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    code = models.CharField(max_length=32)
    name = models.CharField(max_length=160)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    is_active = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1)
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["code", "id"]
        constraints = [
            models.UniqueConstraint(fields=["company", "code"], name="account_company_code"),
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="account_scope"),
            models.CheckConstraint(
                condition=Q(kind__in=["asset", "liability", "equity", "income", "expense"]),
                name="account_kind",
            ),
        ]

    def __str__(self):
        return f"{self.code} · {self.name}"


class AccountingPeriod(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    code = models.CharField(max_length=32)
    name = models.CharField(max_length=160)
    starts_on = models.DateField()
    ends_on = models.DateField()
    is_closed = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=1)
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-starts_on", "id"]
        constraints = [
            models.UniqueConstraint(fields=["company", "code"], name="period_company_code"),
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="period_scope"),
            models.CheckConstraint(
                condition=Q(ends_on__gte=models.F("starts_on")), name="period_date_range"
            ),
        ]

    def __str__(self):
        return self.code


class JournalCounter(TenantOwned):
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    year = models.PositiveSmallIntegerField()
    value = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["company", "year"], name="journal_counter_year")
        ]


class JournalEntry(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    ledger = models.ForeignKey(LedgerSetup, on_delete=models.PROTECT)
    period = models.ForeignKey(AccountingPeriod, on_delete=models.PROTECT)
    entry_date = models.DateField()
    reference = models.CharField(max_length=160, blank=True)
    description = models.CharField(max_length=1000)
    status = models.CharField(
        max_length=10,
        choices=[("draft", "Draft"), ("posted", "Posted"), ("cancelled", "Cancelled")],
        default="draft",
    )
    number = models.CharField(max_length=32, null=True, blank=True)
    version = models.PositiveIntegerField(default=1)
    client_token = models.UUIDField()
    creation_hash = models.CharField(max_length=64)
    independent_posting = models.BooleanField(default=True)
    preparer_ids = models.JSONField(default=list)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    posted_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    reverses = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="reversal_entry"
    )
    cancellation_reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [
            models.Index(fields=["company", "status", "entry_date"], name="journal_report_dates")
        ]
        constraints = [
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="journal_scope"),
            models.UniqueConstraint(fields=["company", "client_token"], name="journal_retry"),
            models.UniqueConstraint(fields=["company", "number"], name="journal_company_number"),
            models.CheckConstraint(
                condition=(
                    Q(
                        status="posted",
                        number__isnull=False,
                        posted_by__isnull=False,
                        posted_at__isnull=False,
                    )
                    | Q(
                        status__in=["draft", "cancelled"],
                        number__isnull=True,
                        posted_by__isnull=True,
                        posted_at__isnull=True,
                    )
                ),
                name="journal_posted_metadata",
            ),
        ]

    def __str__(self):
        return self.number or f"Draft · {self.description}"


class JournalLine(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    journal = models.ForeignKey(JournalEntry, on_delete=models.PROTECT, related_name="lines")
    position = models.PositiveSmallIntegerField()
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="journal_lines")
    debit = models.DecimalField(max_digits=24, decimal_places=4, default=0)
    credit = models.DecimalField(max_digits=24, decimal_places=4, default=0)
    memo = models.CharField(max_length=500, blank=True)
    snapshot = models.JSONField(default=dict)

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["journal", "position"], name="journal_line_position"),
            models.CheckConstraint(
                condition=(Q(debit__gt=0, credit=0) | Q(credit__gt=0, debit=0)),
                name="journal_line_one_side",
            ),
        ]
