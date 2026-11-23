import uuid

from django.db import models
from django.db.models import Q

from foundation.models import Company, TenantOwned, User
from masters.models import Item, Partner, Unit


class SalesOrder(TenantOwned):
    class Status(models.TextChoices):
        BUILDING = "building", "Preparing"
        CONFIRMED = "confirmed", "Confirmed"
        CANCELLED = "cancelled", "Cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    customer = models.ForeignKey(Partner, on_delete=models.PROTECT)
    customer_snapshot = models.JSONField()
    number = models.CharField(max_length=32)
    currency = models.CharField(max_length=3)
    total = models.DecimalField(max_digits=30, decimal_places=4)
    reference = models.CharField(max_length=100, blank=True)
    note = models.CharField(max_length=1000, blank=True)
    client_token = models.UUIDField()
    creation_hash = models.CharField(max_length=64)
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.BUILDING)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    cancelled_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, related_name="+")
    cancelled_at = models.DateTimeField(null=True)
    cancellation_reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [
            models.Index(fields=["company", "status", "created_at"], name="sale_company_history")
        ]
        constraints = [
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="sale_order_scope"),
            models.UniqueConstraint(fields=["company", "number"], name="sale_order_number"),
            models.UniqueConstraint(fields=["company", "client_token"], name="sale_order_retry"),
            models.UniqueConstraint(
                fields=["company", "customer", "reference"],
                condition=Q(status="confirmed") & ~Q(reference=""),
                name="sale_customer_ref_once",
            ),
            models.CheckConstraint(condition=Q(total__gte=0), name="sale_order_total"),
            models.CheckConstraint(
                condition=Q(
                    status__in=["building", "confirmed"],
                    cancelled_by__isnull=True,
                    cancelled_at__isnull=True,
                    cancellation_reason="",
                )
                | (
                    Q(status="cancelled", cancelled_by__isnull=False, cancelled_at__isnull=False)
                    & ~Q(cancellation_reason="")
                ),
                name="sale_order_state",
            ),
        ]


class SalesOrderLine(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    order = models.ForeignKey(SalesOrder, on_delete=models.PROTECT, related_name="lines")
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
            models.UniqueConstraint(fields=["order", "position"], name="sale_line_position"),
            models.UniqueConstraint(fields=["order", "item"], name="sale_line_item_once"),
            models.CheckConstraint(
                condition=Q(
                    position__gte=1,
                    position__lte=50,
                    quantity__gt=0,
                    unit_price__gte=0,
                    amount__gte=0,
                ),
                name="sale_line_values",
            ),
        ]
