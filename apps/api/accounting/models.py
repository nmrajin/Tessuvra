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
    import_token = models.UUIDField(null=True, blank=True, db_index=True)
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
    origin = models.CharField(
        max_length=10,
        choices=[
            ("manual", "Manual"),
            ("stock", "Stock"),
            ("payable", "Payable"),
            ("receivable", "Receivable"),
        ],
        default="manual",
    )
    cancellation_reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [
            models.Index(fields=["company", "status", "entry_date"], name="journal_report_dates")
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(origin__in=["manual", "stock", "payable", "receivable"]),
                name="journal_origin",
            ),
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
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="journal_line_scope"),
            models.CheckConstraint(
                condition=(Q(debit__gt=0, credit=0) | Q(credit__gt=0, debit=0)),
                name="journal_line_one_side",
            ),
        ]


class StockValuationSetup(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.OneToOneField(Company, on_delete=models.PROTECT)
    ledger = models.ForeignKey(LedgerSetup, on_delete=models.PROTECT)
    inventory_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    clearing_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    issue_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    variance_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)
    historical = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="valuation_setup_scope"
            )
        ]


class StockPosting(TenantOwned):
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    setup = models.ForeignKey(StockValuationSetup, on_delete=models.PROTECT)
    receipt = models.ForeignKey(
        "purchasing.GoodsReceipt", null=True, blank=True, on_delete=models.PROTECT
    )
    document = models.ForeignKey(
        "purchasing.StockDocument", null=True, blank=True, on_delete=models.PROTECT
    )
    is_cutover = models.BooleanField(default=False)
    cutover_reference = models.CharField(max_length=160, blank=True)
    cutover_hash = models.CharField(max_length=64, blank=True)
    cutover_offset = models.ForeignKey(Account, null=True, blank=True, on_delete=models.PROTECT)
    is_reversal = models.BooleanField(default=False)
    reverses = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="reversal_posting"
    )
    journal = models.OneToOneField(
        JournalEntry, null=True, blank=True, on_delete=models.PROTECT, related_name="stock_posting"
    )
    finalized = models.BooleanField(default=False)
    clearing_delta = models.DecimalField(max_digits=24, decimal_places=4, default=0)
    posting_date = models.DateField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="stock_posting_scope"),
            models.UniqueConstraint(
                fields=["receipt", "is_reversal"], name="stock_receipt_posting_once"
            ),
            models.UniqueConstraint(
                fields=["document", "is_reversal"], name="stock_document_posting_once"
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        is_cutover=False,
                        cutover_offset__isnull=True,
                        cutover_reference="",
                        cutover_hash="",
                    )
                    & (
                        Q(receipt__isnull=False, document__isnull=True)
                        | Q(receipt__isnull=True, document__isnull=False)
                    )
                )
                | (
                    Q(
                        is_cutover=True,
                        receipt__isnull=True,
                        document__isnull=True,
                        cutover_offset__isnull=False,
                        is_reversal=False,
                    )
                    & ~Q(cutover_reference="")
                    & ~Q(cutover_hash="")
                ),
                name="stock_posting_source",
            ),
            models.UniqueConstraint(
                fields=["company"], condition=Q(is_cutover=True), name="stock_cutover_company_once"
            ),
            models.CheckConstraint(
                condition=Q(is_reversal=True, reverses__isnull=False)
                | Q(is_reversal=False, reverses__isnull=True),
                name="stock_posting_reversal",
            ),
        ]


class StockValue(TenantOwned):
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    posting = models.ForeignKey(StockPosting, on_delete=models.PROTECT, related_name="entries")
    movement = models.OneToOneField(
        "purchasing.StockMovement",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="valuation",
    )
    warehouse = models.ForeignKey("purchasing.Warehouse", on_delete=models.PROTECT)
    item = models.ForeignKey("masters.Item", on_delete=models.PROTECT)
    value_delta = models.DecimalField(max_digits=24, decimal_places=4)
    quantity_after = models.DecimalField(max_digits=30, decimal_places=6)
    value_after = models.DecimalField(max_digits=24, decimal_places=4)

    class Meta:
        ordering = ["id"]
        indexes = [
            models.Index(fields=["company", "warehouse", "item", "-id"], name="stock_value_latest")
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["posting", "warehouse", "item"],
                condition=Q(movement__isnull=True),
                name="stock_cutover_bucket_once",
            ),
            models.CheckConstraint(
                condition=Q(quantity_after__gte=0, value_after__gte=0),
                name="stock_value_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(quantity_after__gt=0) | Q(value_after=0), name="empty_stock_zero_value"
            ),
        ]


class PayableSetup(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.OneToOneField(Company, on_delete=models.PROTECT)
    payable_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    service_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    variance_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    bank_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="payable_setup_scope")
        ]


class PayableOpening(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.OneToOneField(Company, on_delete=models.PROTECT)
    setup = models.ForeignKey(PayableSetup, on_delete=models.PROTECT)
    offset_account = models.ForeignKey(Account, on_delete=models.PROTECT)
    entry_date = models.DateField()
    reference = models.CharField(max_length=100)
    control_total = models.DecimalField(max_digits=24, decimal_places=4)
    invoice_count = models.PositiveSmallIntegerField()
    credit_count = models.PositiveSmallIntegerField(default=0)
    client_token = models.UUIDField()
    creation_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="payable_opening_scope"
            ),
            models.CheckConstraint(
                condition=Q(
                    control_total__gt=0,
                    invoice_count__range=(1, 500),
                    credit_count__range=(0, 500),
                ),
                name="payable_opening_totals",
            ),
        ]


class PayableEntry(TenantOwned):
    class Kind(models.TextChoices):
        BILL = "bill", "Supplier bill"
        CREDIT = "credit", "Supplier credit note"
        PAYMENT = "payment", "Supplier payment"
        REFUND = "refund", "Supplier refund"
        APPLICATION = "apply_credit", "Supplier credit application"
        SERVICE_CREDIT = "service_credit", "Supplier service credit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    setup = models.ForeignKey(PayableSetup, on_delete=models.PROTECT)
    supplier = models.ForeignKey("masters.Partner", on_delete=models.PROTECT)
    supplier_name = models.CharField(max_length=160)
    receipt = models.ForeignKey(
        "purchasing.GoodsReceipt", on_delete=models.PROTECT, null=True, blank=True
    )
    opening = models.ForeignKey(
        PayableOpening, on_delete=models.PROTECT, null=True, blank=True, related_name="bills"
    )
    has_matches = models.BooleanField(default=False)
    expense_account = models.ForeignKey(
        Account, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    bank_account = models.ForeignKey(
        Account, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    service_account = models.ForeignKey(
        Account, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    bill = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="settlements"
    )
    target_bill = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="credit_applications"
    )
    stock_return = models.ForeignKey(
        "purchasing.StockDocument", null=True, blank=True, on_delete=models.PROTECT
    )
    reverses = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="reversal"
    )
    journal = models.OneToOneField(
        JournalEntry, on_delete=models.PROTECT, related_name="payable_entry"
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    reference = models.CharField(max_length=100)
    note = models.CharField(max_length=1000, blank=True)
    amount = models.DecimalField(max_digits=24, decimal_places=4)
    accrual = models.DecimalField(max_digits=24, decimal_places=4, default=0)
    service_cost = models.DecimalField(max_digits=24, decimal_places=4, default=0)
    due_date = models.DateField(null=True, blank=True)
    client_token = models.UUIDField()
    allocation_token = models.UUIDField(null=True, blank=True)
    creation_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [
            models.Index(fields=["company", "kind", "created_at"], name="payable_history"),
            models.Index(fields=["company", "allocation_token"], name="payable_allocation"),
            models.Index(
                fields=["company", "supplier", "kind", "reference"], name="payable_reference"
            ),
        ]
        constraints = [
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="payable_entry_scope"),
            models.UniqueConstraint(fields=["company", "client_token"], name="payable_retry"),
            models.CheckConstraint(
                condition=Q(has_matches=False) | Q(kind="bill"), name="payable_matches_bill_only"
            ),
            models.CheckConstraint(
                condition=Q(bank_account__isnull=True) | Q(kind__in=["payment", "refund"]),
                name="payable_bank_account_kind",
            ),
            models.CheckConstraint(
                condition=Q(service_account__isnull=True) | Q(kind="service_credit"),
                name="payable_service_account_kind",
            ),
            models.CheckConstraint(
                condition=(
                    Q(opening__isnull=True, receipt__isnull=False, expense_account__isnull=True)
                    | Q(
                        kind="bill",
                        opening__isnull=False,
                        receipt__isnull=True,
                        has_matches=False,
                        accrual=0,
                        service_cost=0,
                        expense_account__isnull=True,
                    )
                    | Q(
                        kind="bill",
                        opening__isnull=True,
                        receipt__isnull=True,
                        has_matches=False,
                        accrual=0,
                        service_cost=0,
                        expense_account__isnull=False,
                    )
                    | Q(
                        kind="credit",
                        opening__isnull=False,
                        receipt__isnull=True,
                        has_matches=False,
                        accrual=0,
                        service_cost=0,
                        bill__isnull=True,
                        target_bill__isnull=True,
                        stock_return__isnull=True,
                        expense_account__isnull=True,
                    )
                    | Q(
                        kind__in=["payment", "refund", "apply_credit", "service_credit"],
                        opening__isnull=True,
                        receipt__isnull=True,
                        expense_account__isnull=True,
                    )
                ),
                name="payable_receipt_or_opening",
            ),
            models.CheckConstraint(
                condition=Q(amount__gt=0, accrual__gte=0, service_cost__gte=0),
                name="payable_amounts",
            ),
            models.CheckConstraint(
                condition=Q(
                    kind="bill",
                    bill__isnull=True,
                    target_bill__isnull=True,
                    stock_return__isnull=True,
                    due_date__isnull=False,
                )
                | Q(
                    kind="credit",
                    opening__isnull=True,
                    bill__isnull=False,
                    target_bill__isnull=True,
                    stock_return__isnull=False,
                    due_date__isnull=True,
                )
                | Q(
                    kind="credit",
                    opening__isnull=False,
                    bill__isnull=True,
                    target_bill__isnull=True,
                    stock_return__isnull=True,
                    due_date__isnull=True,
                )
                | Q(
                    kind__in=["payment", "refund"],
                    bill__isnull=False,
                    target_bill__isnull=True,
                    stock_return__isnull=True,
                    due_date__isnull=True,
                )
                | Q(
                    kind="apply_credit",
                    bill__isnull=False,
                    target_bill__isnull=False,
                    stock_return__isnull=True,
                    due_date__isnull=True,
                )
                & ~Q(bill=models.F("target_bill"))
                | Q(
                    kind="service_credit",
                    bill__isnull=False,
                    target_bill__isnull=True,
                    stock_return__isnull=True,
                    due_date__isnull=True,
                    service_account__isnull=False,
                ),
                name="payable_source_kind",
            ),
        ]


class PayableMatch(TenantOwned):
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    bill = models.ForeignKey(PayableEntry, on_delete=models.PROTECT, related_name="matches")
    receipt_line = models.ForeignKey(
        "purchasing.ReceiptLine", on_delete=models.PROTECT, related_name="payable_matches"
    )
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    accrual = models.DecimalField(max_digits=24, decimal_places=4)
    service_cost = models.DecimalField(max_digits=24, decimal_places=4)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=["bill", "receipt_line"], name="supplier_match_line_once"
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0, accrual__gte=0, service_cost__gte=0),
                name="supplier_match_quantities",
            ),
        ]


class ReceivableSetup(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.OneToOneField(Company, on_delete=models.PROTECT)
    receivable_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    revenue_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    bank_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="receivable_setup_scope"
            )
        ]


class ReceivableOpening(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.OneToOneField(Company, on_delete=models.PROTECT)
    setup = models.ForeignKey(ReceivableSetup, on_delete=models.PROTECT)
    offset_account = models.ForeignKey(Account, on_delete=models.PROTECT)
    entry_date = models.DateField()
    reference = models.CharField(max_length=100)
    control_total = models.DecimalField(max_digits=24, decimal_places=4)
    invoice_count = models.PositiveSmallIntegerField()
    credit_count = models.PositiveSmallIntegerField(default=0)
    client_token = models.UUIDField()
    creation_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="receivable_opening_scope"
            ),
            models.CheckConstraint(
                condition=Q(
                    control_total__gt=0,
                    invoice_count__range=(1, 500),
                    credit_count__range=(0, 500),
                ),
                name="receivable_opening_totals",
            ),
        ]


class ReceivableEntry(TenantOwned):
    class Kind(models.TextChoices):
        INVOICE = "invoice", "Customer invoice"
        COLLECTION = "collection", "Customer collection"
        CREDIT = "credit", "Customer credit note"
        REFUND = "refund", "Customer refund"
        APPLICATION = "apply_credit", "Customer credit application"
        SERVICE_CREDIT = "service_credit", "Customer service credit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    setup = models.ForeignKey(ReceivableSetup, on_delete=models.PROTECT)
    fulfillment = models.ForeignKey(
        "sales.SalesFulfillment", on_delete=models.PROTECT, null=True, blank=True
    )
    opening = models.ForeignKey(
        ReceivableOpening,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="documents",
    )
    customer = models.ForeignKey(
        "masters.Partner", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    customer_name = models.CharField(max_length=160, blank=True)
    document_date = models.DateField(null=True, blank=True)
    invoice = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="settlements"
    )
    target_invoice = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="credit_applications"
    )
    bank_account = models.ForeignKey(
        Account, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    service_account = models.ForeignKey(
        Account, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    stock_return = models.ForeignKey(
        "purchasing.StockDocument", null=True, blank=True, on_delete=models.PROTECT
    )
    reverses = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="reversal"
    )
    journal = models.OneToOneField(
        JournalEntry, on_delete=models.PROTECT, related_name="receivable_entry"
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    reference = models.CharField(max_length=100)
    note = models.CharField(max_length=1000, blank=True)
    amount = models.DecimalField(max_digits=24, decimal_places=4)
    due_date = models.DateField(null=True, blank=True)
    client_token = models.UUIDField()
    allocation_token = models.UUIDField(null=True, blank=True)
    creation_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)

    @property
    def party_name(self):
        return self.customer_name or self.fulfillment.order.customer_snapshot["name"]

    @property
    def party_address(self):
        if self.fulfillment_id:
            return self.fulfillment.order.customer_snapshot.get("address", "")
        return self.customer.address

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [
            models.Index(fields=["company", "kind", "created_at"], name="receivable_history"),
            models.Index(fields=["company", "allocation_token"], name="receivable_allocation"),
            models.Index(fields=["company", "kind", "reference"], name="receivable_reference"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="receivable_entry_scope"
            ),
            models.UniqueConstraint(fields=["company", "client_token"], name="receivable_retry"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="receivable_positive_amount"),
            models.CheckConstraint(
                condition=Q(bank_account__isnull=True) | Q(kind__in=["collection", "refund"]),
                name="receivable_bank_account_kind",
            ),
            models.CheckConstraint(
                condition=Q(service_account__isnull=True) | Q(kind="service_credit"),
                name="receivable_service_account_kind",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        fulfillment__isnull=False,
                        opening__isnull=True,
                        customer__isnull=True,
                        customer_name="",
                        document_date__isnull=True,
                    )
                    | Q(
                        fulfillment__isnull=True,
                        opening__isnull=False,
                        customer__isnull=False,
                        document_date__isnull=False,
                        kind__in=["invoice", "credit"],
                    )
                    | Q(
                        fulfillment__isnull=True,
                        opening__isnull=True,
                        customer__isnull=False,
                        document_date__isnull=True,
                        kind__in=["collection", "refund", "apply_credit", "service_credit"],
                    )
                ),
                name="receivable_origin_scope",
            ),
            models.CheckConstraint(
                condition=Q(
                    kind="invoice",
                    target_invoice__isnull=True,
                    invoice__isnull=True,
                    due_date__isnull=False,
                    stock_return__isnull=True,
                )
                | Q(
                    kind="collection",
                    target_invoice__isnull=True,
                    invoice__isnull=False,
                    due_date__isnull=True,
                    stock_return__isnull=True,
                )
                | Q(
                    kind="credit",
                    target_invoice__isnull=True,
                    invoice__isnull=False,
                    due_date__isnull=True,
                    stock_return__isnull=False,
                    opening__isnull=True,
                )
                | Q(
                    kind="credit",
                    target_invoice__isnull=True,
                    invoice__isnull=True,
                    due_date__isnull=True,
                    stock_return__isnull=True,
                    opening__isnull=False,
                )
                | Q(
                    kind="refund",
                    invoice__isnull=False,
                    due_date__isnull=True,
                    stock_return__isnull=True,
                    target_invoice__isnull=True,
                )
                | (
                    Q(
                        kind="apply_credit",
                        invoice__isnull=False,
                        due_date__isnull=True,
                        stock_return__isnull=True,
                        target_invoice__isnull=False,
                    )
                    & ~Q(target_invoice=models.F("invoice"))
                )
                | Q(
                    kind="service_credit",
                    invoice__isnull=False,
                    due_date__isnull=True,
                    stock_return__isnull=True,
                    target_invoice__isnull=True,
                    opening__isnull=True,
                    service_account__isnull=False,
                ),
                name="receivable_source_kind",
            ),
            models.UniqueConstraint(
                fields=["stock_return"],
                condition=Q(kind="credit", reverses__isnull=True),
                name="receivable_credit_stock_return_once",
            ),
        ]


class BankStatement(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    account = models.ForeignKey(Account, on_delete=models.PROTECT)
    reference = models.CharField(max_length=100)
    starts_on = models.DateField()
    ends_on = models.DateField()
    opening_balance = models.DecimalField(max_digits=24, decimal_places=4)
    closing_balance = models.DecimalField(max_digits=24, decimal_places=4)
    line_count = models.PositiveSmallIntegerField()
    status = models.CharField(
        max_length=8,
        choices=[("open", "Open"), ("closed", "Reconciled"), ("void", "Voided")],
        default="open",
    )
    book_balance = models.DecimalField(max_digits=38, decimal_places=4, null=True)
    outstanding = models.DecimalField(max_digits=38, decimal_places=4, null=True)
    void_reason = models.CharField(max_length=1000, blank=True)
    client_token = models.UUIDField()
    creation_hash = models.CharField(max_length=64)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, related_name="+")
    resolved_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-ends_on", "id"]
        indexes = [
            models.Index(fields=["company", "account", "ends_on"], name="bank_statement_dates")
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="bank_statement_scope"
            ),
            models.UniqueConstraint(
                fields=["company", "client_token"], name="bank_statement_retry"
            ),
            models.CheckConstraint(
                condition=Q(ends_on__gte=models.F("starts_on"), line_count__lte=500),
                name="bank_statement_period",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status="open",
                        resolved_at=None,
                        resolved_by=None,
                        book_balance=None,
                        outstanding=None,
                        void_reason="",
                    )
                    | Q(
                        status="closed",
                        resolved_at__isnull=False,
                        resolved_by__isnull=False,
                        book_balance__isnull=False,
                        outstanding__isnull=False,
                        void_reason="",
                    )
                    | (
                        Q(
                            status="void",
                            resolved_at__isnull=False,
                            resolved_by__isnull=False,
                            book_balance=None,
                            outstanding=None,
                        )
                        & ~Q(void_reason="")
                    )
                ),
                name="bank_statement_resolution",
            ),
        ]


class BankStatementLine(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    statement = models.ForeignKey(BankStatement, on_delete=models.PROTECT, related_name="lines")
    position = models.PositiveSmallIntegerField()
    entry_date = models.DateField()
    reference = models.CharField(max_length=160)
    amount = models.DecimalField(max_digits=24, decimal_places=4)
    journal_line = models.OneToOneField(
        JournalLine, on_delete=models.PROTECT, null=True, related_name="statement_match"
    )
    version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(
                fields=["statement", "position"], name="bank_statement_position"
            ),
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="bank_statement_line_scope"
            ),
            models.CheckConstraint(
                condition=Q(position__gt=0, version__gt=0) & ~Q(amount=0),
                name="bank_statement_line_values",
            ),
        ]


class BankLineMatch(TenantOwned):
    """Links a bank transaction to a posted ledger line outside the one-to-one match.

    A bank line with several rows is a group (one bank line, many ledger lines). A ledger line
    with several rows is a split (many bank lines of one statement, one ledger line).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    statement_line = models.ForeignKey(
        BankStatementLine, on_delete=models.PROTECT, related_name="group_matches"
    )
    journal_line = models.ForeignKey(
        JournalLine, on_delete=models.PROTECT, related_name="statement_group_matches"
    )
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["statement_line", "journal_line"], name="bank_line_match_pair"
            ),
        ]
