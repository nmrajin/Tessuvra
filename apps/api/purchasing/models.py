import uuid
from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from foundation.models import Company, TenantOwned, User, WorkReference
from masters.models import Item, Partner, Unit


class ApprovalPolicy(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    approver_ids = models.JSONField(default=list)
    required_approvals = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(10)]
    )
    version = models.PositiveIntegerField(default=1, editable=False)
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["company"], name="company_requisition_policy"),
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="requisition_policy_scope"
            ),
            models.CheckConstraint(
                condition=Q(required_approvals__gte=1, required_approvals__lte=10),
                name="policy_approval_range",
            ),
        ]


class NumberSequence(TenantOwned):
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    year = models.PositiveSmallIntegerField()
    value = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["company", "year"], name="company_requisition_year")
        ]


class Requisition(TenantOwned):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SUBMITTED = "submitted", "Awaiting approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    client_token = models.UUIDField(editable=False)
    creation_hash = models.CharField(max_length=64, editable=False)
    number = models.CharField(max_length=32, null=True, blank=True, editable=False)
    title = models.CharField(max_length=160)
    purpose = models.TextField(blank=True, max_length=2000)
    cancellation_reason = models.CharField(max_length=1000, blank=True, editable=False)
    needed_by = models.DateField(null=True, blank=True)
    supplier = models.ForeignKey(Partner, null=True, blank=True, on_delete=models.PROTECT)
    work_reference = models.ForeignKey(
        WorkReference, null=True, blank=True, on_delete=models.PROTECT
    )
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.DRAFT, editable=False
    )
    version = models.PositiveIntegerField(default=1, editable=False)
    policy = models.ForeignKey(ApprovalPolicy, null=True, blank=True, on_delete=models.PROTECT)
    policy_snapshot = models.JSONField(default=dict, editable=False)
    supplier_snapshot = models.JSONField(default=dict, editable=False)
    work_snapshot = models.JSONField(default=dict, editable=False)
    created_by = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="requisitions_created"
    )
    updated_by = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="requisitions_updated"
    )
    submitted_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.PROTECT, related_name="requisitions_submitted"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    submitted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [
            models.Index(
                fields=["company", "status", "-created_at"], name="requisition_status_list"
            )
        ]

        constraints = [
            models.UniqueConstraint(
                fields=["company", "client_token"], name="requisition_idempotency"
            ),
            models.UniqueConstraint(
                fields=["company", "number"], name="company_requisition_number"
            ),
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="requisition_scope_identity"
            ),
            models.CheckConstraint(
                condition=Q(status__in=["draft", "submitted", "approved", "rejected", "cancelled"]),
                name="requisition_status_valid",
            ),
        ]

    def __str__(self):
        return f"{self.number or 'Draft'} · {self.title}"


class RequisitionLine(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    requisition = models.ForeignKey(Requisition, on_delete=models.CASCADE, related_name="lines")
    position = models.PositiveSmallIntegerField()
    item = models.ForeignKey(Item, on_delete=models.PROTECT)
    unit = models.ForeignKey(Unit, on_delete=models.PROTECT)
    quantity = models.DecimalField(
        max_digits=18, decimal_places=6, validators=[MinValueValidator(Decimal("0.000001"))]
    )
    note = models.CharField(max_length=500, blank=True)
    snapshot = models.JSONField(default=dict)

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(
                fields=["requisition", "position"], name="requisition_line_position"
            ),
            models.UniqueConstraint(
                fields=["id", "requisition", "item", "unit", "company", "tenant"],
                name="pr_line_source_scope",
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0), name="requisition_quantity_positive"
            ),
        ]


class ApprovalDecision(TenantOwned):
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    requisition = models.ForeignKey(Requisition, on_delete=models.PROTECT, related_name="decisions")
    actor = models.ForeignKey(User, on_delete=models.PROTECT)
    approved = models.BooleanField()
    note = models.CharField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["requisition", "actor"], name="one_requisition_decision"
            )
        ]


class DocumentCounter(TenantOwned):
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    kind = models.CharField(
        max_length=2,
        choices=[
            ("PO", "Purchase order"),
            ("GR", "Goods receipt"),
            ("ST", "Stock transfer"),
            ("SI", "Stock issue"),
            ("SR", "Supplier return"),
            ("SO", "Sales order"),
            ("SD", "Sales fulfillment"),
            ("CI", "Customer invoice"),
            ("CU", "Customer stock return"),
            ("CN", "Customer credit note"),
            ("CA", "Customer credit application"),
            ("SA", "Supplier credit application"),
            ("OB", "Opening stock"),
            ("SC", "Stock count adjustment"),
        ],
    )
    year = models.PositiveSmallIntegerField()
    value = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["company", "kind", "year"], name="procurement_counter"),
            models.CheckConstraint(
                condition=Q(
                    kind__in=[
                        "PO",
                        "GR",
                        "ST",
                        "SI",
                        "SR",
                        "SO",
                        "SD",
                        "CI",
                        "CU",
                        "CN",
                        "CA",
                        "SA",
                        "OB",
                        "SC",
                    ]
                ),
                name="procurement_counter_kind",
            ),
        ]


class Warehouse(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    code = models.CharField(max_length=32)
    name = models.CharField(max_length=160)
    is_active = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1)
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["code", "id"]
        constraints = [
            models.UniqueConstraint(fields=["company", "code"], name="warehouse_company_code"),
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="warehouse_scope"),
        ]

    def __str__(self):
        return f"{self.code} · {self.name}"


class PurchaseOrder(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    requisition = models.OneToOneField(
        Requisition, on_delete=models.PROTECT, related_name="purchase_order"
    )
    number = models.CharField(max_length=32)
    supplier = models.ForeignKey(Partner, on_delete=models.PROTECT)
    supplier_snapshot = models.JSONField()
    currency = models.CharField(max_length=3)
    total = models.DecimalField(max_digits=30, decimal_places=4)
    note = models.CharField(max_length=1000, blank=True)
    status = models.CharField(
        max_length=10, default="issued", choices=[("issued", "Issued"), ("cancelled", "Cancelled")]
    )
    version = models.PositiveIntegerField(default=1)
    creation_hash = models.CharField(max_length=64)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    cancellation_reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["company", "number"], name="po_company_number"),
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="po_scope"),
            models.UniqueConstraint(
                fields=["id", "requisition", "company", "tenant"], name="po_requisition_scope"
            ),
            models.CheckConstraint(
                condition=Q(status__in=["issued", "cancelled"]), name="po_status"
            ),
            models.CheckConstraint(condition=Q(total__gte=0), name="po_total_nonnegative"),
        ]


class PurchaseOrderLine(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name="lines")
    requisition = models.ForeignKey(Requisition, on_delete=models.PROTECT)
    requisition_line = models.OneToOneField(RequisitionLine, on_delete=models.PROTECT)
    item = models.ForeignKey(Item, on_delete=models.PROTECT)
    unit = models.ForeignKey(Unit, on_delete=models.PROTECT)
    position = models.PositiveSmallIntegerField()
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    unit_price = models.DecimalField(max_digits=16, decimal_places=4)
    amount = models.DecimalField(max_digits=30, decimal_places=4)
    snapshot = models.JSONField()

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["order", "position"], name="po_line_position"),
            models.UniqueConstraint(
                fields=["id", "order", "item", "unit", "company", "tenant"], name="po_line_scope"
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0, unit_price__gte=0, amount__gte=0),
                name="po_line_amount_valid",
            ),
        ]


class GoodsReceipt(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name="receipts")
    warehouse = models.ForeignKey(Warehouse, null=True, blank=True, on_delete=models.PROTECT)
    number = models.CharField(max_length=32)
    client_token = models.UUIDField()
    creation_hash = models.CharField(max_length=64)
    note = models.CharField(max_length=1000, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    reversed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversal_reason = models.CharField(max_length=1000, blank=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["company", "number"], name="gr_company_number"),
            models.UniqueConstraint(fields=["company", "client_token"], name="gr_idempotency"),
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="gr_scope"),
            models.UniqueConstraint(
                fields=["id", "order", "company", "tenant"], name="gr_order_scope"
            ),
            models.UniqueConstraint(
                fields=["id", "warehouse", "company", "tenant"], name="gr_warehouse_scope"
            ),
        ]


class ReceiptLine(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    receipt = models.ForeignKey(GoodsReceipt, on_delete=models.PROTECT, related_name="lines")
    order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT)
    order_line = models.ForeignKey(PurchaseOrderLine, on_delete=models.PROTECT)
    warehouse = models.ForeignKey(Warehouse, null=True, blank=True, on_delete=models.PROTECT)
    item = models.ForeignKey(Item, on_delete=models.PROTECT)
    unit = models.ForeignKey(Unit, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)

    class Meta:
        ordering = ["order_line__position"]
        constraints = [
            models.UniqueConstraint(fields=["receipt", "order_line"], name="gr_line_once"),
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="gr_line_company_scope"
            ),
            models.UniqueConstraint(
                fields=["id", "warehouse", "item", "unit", "company", "tenant"],
                name="gr_line_movement_scope",
            ),
            models.UniqueConstraint(
                fields=["id", "receipt", "warehouse", "item", "unit", "company", "tenant"],
                name="gr_line_return_scope",
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="gr_quantity_positive"),
        ]


class StockMovement(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    receipt_line = models.ForeignKey(ReceiptLine, null=True, blank=True, on_delete=models.PROTECT)
    document_line = models.ForeignKey(
        "StockDocumentLine", null=True, blank=True, on_delete=models.PROTECT
    )
    warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT)
    item = models.ForeignKey(Item, on_delete=models.PROTECT)
    unit = models.ForeignKey(Unit, on_delete=models.PROTECT)
    kind = models.CharField(
        max_length=16,
        choices=[
            ("receipt", "Receipt"),
            ("reversal", "Reversal"),
            ("stock_out", "Stock out"),
            ("stock_in", "Stock in"),
            ("undo_out", "Reversal out"),
            ("undo_in", "Reversal in"),
        ],
    )
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    actor = models.ForeignKey(User, on_delete=models.PROTECT)
    occurred_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-occurred_at", "id"]
        indexes = [
            models.Index(fields=["company", "warehouse", "item"], name="stock_balance_lookup")
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["id", "warehouse", "item", "company", "tenant"], name="movement_value_scope"
            ),
            models.UniqueConstraint(
                fields=["receipt_line", "kind"], name="stock_receipt_effect_once"
            ),
            models.UniqueConstraint(
                fields=["document_line", "kind"], name="stock_document_effect_once"
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        receipt_line__isnull=False,
                        document_line__isnull=True,
                        kind__in=["receipt", "reversal"],
                    )
                    | Q(
                        receipt_line__isnull=True,
                        document_line__isnull=False,
                        kind__in=["stock_out", "stock_in", "undo_out", "undo_in"],
                    )
                ),
                name="stock_movement_source",
            ),
            models.CheckConstraint(
                condition=Q(kind__in=["receipt", "stock_in", "undo_in"], quantity__gt=0)
                | Q(kind__in=["reversal", "stock_out", "undo_out"], quantity__lt=0),
                name="stock_movement_sign",
            ),
        ]


class StockDocument(TenantOwned):
    class Kind(models.TextChoices):
        TRANSFER = "transfer", "Warehouse transfer"
        ISSUE = "issue", "Stock issue"
        SUPPLIER_RETURN = "supplier_return", "Supplier return"
        CUSTOMER_RETURN = "customer_return", "Customer return"
        OPENING = "opening", "Opening stock"
        COUNT = "count", "Stock count adjustment"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    number = models.CharField(max_length=32)
    client_token = models.UUIDField()
    creation_hash = models.CharField(max_length=64)
    import_token = models.UUIDField(null=True, blank=True, db_index=True)
    reason = models.CharField(max_length=1000)
    reference = models.CharField(max_length=160, blank=True)
    receipt = models.ForeignKey(GoodsReceipt, null=True, blank=True, on_delete=models.PROTECT)
    offset_account = models.ForeignKey(
        "accounting.Account", null=True, blank=True, on_delete=models.PROTECT
    )
    version = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    reversed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    reversed_at = models.DateTimeField(null=True, blank=True)
    is_reversed = models.GeneratedField(
        expression=Q(reversed_at__isnull=False),
        output_field=models.BooleanField(),
        db_persist=True,
    )
    reversal_reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [
            models.Index(fields=["company", "kind", "-created_at"], name="stock_document_list")
        ]
        constraints = [
            models.UniqueConstraint(fields=["company", "number"], name="stock_document_number"),
            models.UniqueConstraint(
                fields=["company", "client_token"], name="stock_document_retry"
            ),
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="stock_document_scope"
            ),
            models.UniqueConstraint(
                fields=["id", "company", "tenant", "is_reversed"],
                name="stock_document_reversal_scope",
            ),
            models.UniqueConstraint(
                fields=["id", "kind", "company", "tenant"], name="stock_document_kind_scope"
            ),
            models.UniqueConstraint(
                fields=["id", "receipt", "company", "tenant"], name="stock_document_receipt_scope"
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind="supplier_return", receipt__isnull=False)
                    | Q(
                        kind__in=["transfer", "issue", "customer_return", "opening", "count"],
                        receipt__isnull=True,
                    )
                ),
                name="stock_document_source",
            ),
            models.CheckConstraint(
                condition=Q(kind="opening") | Q(offset_account__isnull=True),
                name="stock_offset_only_opening",
            ),
        ]

    def __str__(self):
        return self.number


class StockDocumentLine(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    document = models.ForeignKey(StockDocument, on_delete=models.PROTECT, related_name="entries")
    document_kind = models.CharField(max_length=16, choices=StockDocument.Kind.choices)
    position = models.PositiveSmallIntegerField()
    direction = models.CharField(max_length=3, choices=[("out", "Out"), ("in", "In")])
    warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT)
    item = models.ForeignKey(Item, on_delete=models.PROTECT)
    unit = models.ForeignKey(Unit, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    snapshot = models.JSONField()
    on_hand_before = models.DecimalField(max_digits=38, decimal_places=6, null=True, blank=True)
    counted_quantity = models.DecimalField(max_digits=38, decimal_places=6, null=True, blank=True)
    entered_value = models.DecimalField(max_digits=24, decimal_places=4, null=True, blank=True)
    receipt = models.ForeignKey(GoodsReceipt, null=True, blank=True, on_delete=models.PROTECT)
    receipt_line = models.ForeignKey(ReceiptLine, null=True, blank=True, on_delete=models.PROTECT)
    dispatch_line = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="customer_returns"
    )

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "position"], name="stock_document_line_position"
            ),
            models.UniqueConstraint(
                fields=["id", "warehouse", "item", "unit", "company", "tenant"],
                name="stock_document_line_scope",
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="stock_document_quantity"),
            models.UniqueConstraint(
                fields=["document", "dispatch_line"], name="customer_return_source_once"
            ),
            models.CheckConstraint(
                condition=Q(document_kind="customer_return", dispatch_line__isnull=False)
                | (~Q(document_kind="customer_return") & Q(dispatch_line__isnull=True)),
                name="customer_return_requires_dispatch",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        document_kind="supplier_return",
                        direction="out",
                        receipt__isnull=False,
                        receipt_line__isnull=False,
                    )
                    | Q(
                        document_kind="issue",
                        direction="out",
                        receipt__isnull=True,
                        receipt_line__isnull=True,
                    )
                    | Q(
                        document_kind="customer_return",
                        direction="in",
                        receipt__isnull=True,
                        receipt_line__isnull=True,
                    )
                    | Q(
                        document_kind="transfer",
                        direction__in=["out", "in"],
                        receipt__isnull=True,
                        receipt_line__isnull=True,
                    )
                    | Q(
                        document_kind="opening",
                        direction="in",
                        receipt__isnull=True,
                        receipt_line__isnull=True,
                    )
                    | Q(
                        document_kind="count",
                        receipt__isnull=True,
                        receipt_line__isnull=True,
                    )
                ),
                name="stock_document_line_source",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        document_kind__in=["opening", "count"],
                        on_hand_before__isnull=False,
                        on_hand_before__gte=0,
                        counted_quantity__isnull=False,
                        counted_quantity__gte=0,
                    )
                    | (
                        ~Q(document_kind__in=["opening", "count"])
                        & Q(
                            on_hand_before__isnull=True,
                            counted_quantity__isnull=True,
                            entered_value__isnull=True,
                        )
                    )
                ),
                name="stock_correction_counts",
            ),
            models.CheckConstraint(
                condition=Q(entered_value__isnull=True)
                | Q(direction="in", on_hand_before=0, entered_value__gte=0),
                name="stock_correction_entered_value",
            ),
        ]
