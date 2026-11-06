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
        max_length=2, choices=[("PO", "Purchase order"), ("GR", "Goods receipt")]
    )
    year = models.PositiveSmallIntegerField()
    value = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["company", "kind", "year"], name="procurement_counter"),
            models.CheckConstraint(
                condition=Q(kind__in=["PO", "GR"]), name="procurement_counter_kind"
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
                fields=["id", "warehouse", "item", "unit", "company", "tenant"],
                name="gr_line_movement_scope",
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="gr_quantity_positive"),
        ]


class StockMovement(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    receipt_line = models.ForeignKey(ReceiptLine, on_delete=models.PROTECT)
    warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT)
    item = models.ForeignKey(Item, on_delete=models.PROTECT)
    unit = models.ForeignKey(Unit, on_delete=models.PROTECT)
    kind = models.CharField(
        max_length=8, choices=[("receipt", "Receipt"), ("reversal", "Reversal")]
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
                fields=["receipt_line", "kind"], name="stock_receipt_effect_once"
            ),
            models.CheckConstraint(
                condition=Q(kind="receipt", quantity__gt=0) | Q(kind="reversal", quantity__lt=0),
                name="stock_movement_sign",
            ),
        ]
