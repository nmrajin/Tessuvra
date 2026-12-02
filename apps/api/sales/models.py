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
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="sale_line_scope"),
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


class SalesReservation(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    order_line = models.ForeignKey(
        SalesOrderLine, on_delete=models.PROTECT, related_name="reservations"
    )
    warehouse = models.ForeignKey("purchasing.Warehouse", on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    client_token = models.UUIDField()
    allocation_token = models.UUIDField(null=True, blank=True)
    creation_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    released_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+", null=True)
    released_at = models.DateTimeField(null=True)
    release_reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [models.Index(fields=["company", "allocation_token"], name="sale_resv_alloc")]
        constraints = [
            models.UniqueConstraint(
                fields=["id", "order_line", "company", "tenant"], name="sale_reservation_scope"
            ),
            models.UniqueConstraint(
                fields=["company", "client_token"], name="sale_reservation_retry"
            ),
            models.UniqueConstraint(
                fields=["order_line", "warehouse"],
                condition=Q(released_at__isnull=True),
                name="sale_reservation_open_once",
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="sale_reservation_quantity"),
            models.CheckConstraint(
                condition=Q(released_at__isnull=True, released_by__isnull=True, release_reason="")
                | (Q(released_at__isnull=False, released_by__isnull=False) & ~Q(release_reason="")),
                name="sale_reservation_release",
            ),
        ]


class SalesFulfillment(TenantOwned):
    class Status(models.TextChoices):
        BUILDING = "building", "Preparing"
        POSTED = "posted", "Posted"
        REVERSED = "reversed", "Reversed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    order = models.ForeignKey(SalesOrder, on_delete=models.PROTECT, related_name="fulfillments")
    warehouse = models.ForeignKey("purchasing.Warehouse", null=True, on_delete=models.PROTECT)
    stock_document = models.OneToOneField(
        "purchasing.StockDocument", null=True, on_delete=models.PROTECT
    )
    number = models.CharField(max_length=32)
    note = models.CharField(max_length=1000, blank=True)
    client_token = models.UUIDField()
    creation_hash = models.CharField(max_length=64)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.BUILDING)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    reversed_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    reversed_at = models.DateTimeField(null=True)
    reversal_reason = models.CharField(max_length=1000, blank=True)
    is_reversed = models.GeneratedField(
        expression=Q(reversed_at__isnull=False),
        output_field=models.BooleanField(),
        db_persist=True,
    )

    def __str__(self):
        return self.number

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="sale_delivery_scope"),
            models.UniqueConstraint(fields=["company", "number"], name="sale_delivery_number"),
            models.UniqueConstraint(fields=["company", "client_token"], name="sale_delivery_retry"),
            models.CheckConstraint(
                condition=Q(warehouse__isnull=True, stock_document__isnull=True)
                | Q(warehouse__isnull=False, stock_document__isnull=False),
                name="sale_delivery_warehouse",
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=["building", "posted"],
                    reversed_at__isnull=True,
                    reversed_by__isnull=True,
                    reversal_reason="",
                )
                | (
                    Q(status="reversed", reversed_at__isnull=False, reversed_by__isnull=False)
                    & ~Q(reversal_reason="")
                ),
                name="sale_delivery_state",
            ),
        ]


class SalesFulfillmentLine(TenantOwned):
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    fulfillment = models.ForeignKey(
        SalesFulfillment, on_delete=models.PROTECT, related_name="lines"
    )
    order_line = models.ForeignKey(SalesOrderLine, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    reservation = models.ForeignKey(
        SalesReservation, on_delete=models.PROTECT, null=True, related_name="dispatches"
    )
    reserved_quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)

    class Meta:
        ordering = ["order_line__position"]
        constraints = [
            models.UniqueConstraint(
                fields=["fulfillment", "order_line"], name="sale_delivery_line_once"
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="sale_delivery_quantity"),
            models.CheckConstraint(
                condition=Q(reservation__isnull=True, reserved_quantity=0)
                | Q(
                    reservation__isnull=False,
                    reserved_quantity__gt=0,
                    reserved_quantity__lte=models.F("quantity"),
                ),
                name="sale_delivery_reservation_quantity",
            ),
        ]
