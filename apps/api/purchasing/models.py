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
