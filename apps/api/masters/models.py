import uuid

from django.core.validators import MaxValueValidator, RegexValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from foundation.models import Company, TenantOwned, User

code_validator = RegexValidator(
    r"^[A-Z0-9][A-Z0-9._-]*$", "Use letters, digits, dots, underscores or hyphens."
)


class MasterRecord(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    code = models.CharField(max_length=32, validators=[code_validator])
    name = models.CharField(max_length=160)
    is_active = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1, editable=False)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ["code", "id"]

    def __str__(self):
        return f"{self.code} · {self.name}"


class Unit(MasterRecord):
    decimal_places = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(6)])

    class Meta(MasterRecord.Meta):
        constraints = [
            models.UniqueConstraint(Lower("code"), "company", name="unit_company_code_ci"),
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="unit_scope_identity"),
            models.CheckConstraint(condition=Q(decimal_places__lte=6), name="unit_precision_range"),
        ]


class Item(MasterRecord):
    class Kind(models.TextChoices):
        STOCK = "stock", "Stock item"
        SERVICE = "service", "Service"

    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.STOCK)
    base_unit = models.ForeignKey(Unit, on_delete=models.PROTECT)
    description = models.TextField(blank=True, max_length=2000)

    class Meta(MasterRecord.Meta):
        constraints = [
            models.UniqueConstraint(Lower("code"), "company", name="item_company_code_ci"),
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="item_scope_identity"),
            models.UniqueConstraint(
                fields=["id", "base_unit", "company", "tenant"], name="item_unit_scope_identity"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=["stock", "service"]), name="item_kind_valid"
            ),
        ]


class Partner(MasterRecord):
    is_customer = models.BooleanField(default=False)
    is_supplier = models.BooleanField(default=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(blank=True, max_length=40)
    address = models.TextField(blank=True, max_length=1000)

    class Meta(MasterRecord.Meta):
        constraints = [
            models.UniqueConstraint(Lower("code"), "company", name="partner_company_code_ci"),
            models.UniqueConstraint(
                fields=["id", "company", "tenant"], name="partner_scope_identity"
            ),
            models.CheckConstraint(
                condition=Q(is_customer=True) | Q(is_supplier=True), name="partner_has_role"
            ),
        ]
