"""Wire representations for foundation, identity and access routes."""

from drf_spectacular.utils import OpenApiParameter, inline_serializer
from rest_framework import serializers

from .access import PERMISSIONS
from .models import AccountEvent


class FoundationError(serializers.Serializer):
    code = serializers.CharField()
    detail = serializers.CharField()
    fields = serializers.DictField()


ERRORS = dict.fromkeys((400, 403, 404, 409, 429), FoundationError)
PAGE_PARAMETER = OpenApiParameter("page", int)
SEARCH_PARAMETER = OpenApiParameter("search", str)
PERMISSION_CHOICES = list(PERMISSIONS)
ROLE_CHOICES = ["admin", "member"]

BOOTSTRAP_GRANTS = {
    "configure_company": "configuration.read",
    "draft_configuration": "configuration.draft",
    "publish_configuration": "configuration.publish",
    "read_work_reference": "work.read",
    "create_work_reference": "work.create",
    "read_activity": "audit.read",
    "manage_access": "access.manage",
    "read_catalog": "catalog.read",
    "export_catalog": "catalog.export",
    "import_catalog": "catalog.import",
    "manage_catalog": "catalog.manage",
    "read_partners": "partners.read",
    "export_partners": "partners.export",
    "import_partners": "partners.import",
    "manage_partners": "partners.manage",
    "issue_orders": "purchasing.order",
    "receive_orders": "purchasing.receive",
    "reverse_receipts": "purchasing.reverse",
    "read_inventory": "inventory.read",
    "manage_inventory": "inventory.manage",
    "transfer_stock": "inventory.transfer",
    "issue_stock": "inventory.issue",
    "open_stock": "inventory.opening",
    "count_stock": "inventory.count",
    "reverse_stock": "inventory.reverse",
    "return_stock": "purchasing.return",
    "read_finance": "finance.read",
    "reconcile_bank": "finance.reconcile",
    "export_finance": "finance.export",
    "export_stock": "inventory.export",
    "export_orders": "orders.export",
    "read_sales": "sales.read",
    "confirm_sales_orders": "sales.order",
    "cancel_sales_orders": "sales.cancel",
    "fulfill_sales_orders": "sales.fulfill",
    "reserve_sales_stock": "sales.reserve",
    "reverse_sales_fulfillment": "sales.reverse",
    "read_payables": "payables.read",
    "post_payables": "payables.post",
    "post_unmatched_payables": "payables.post_unmatched",
    "import_supplier_opening": "payables.opening",
    "pay_suppliers": "payables.pay",
    "refund_from_suppliers": "payables.refund",
    "apply_supplier_credit": "payables.apply_credit",
    "service_credit_suppliers": "payables.service_credit",
    "reverse_payables": "payables.reverse",
    "read_receivables": "receivables.read",
    "import_customer_opening": "receivables.import_opening",
    "invoice_customers": "receivables.invoice",
    "collect_receivables": "receivables.collect",
    "return_customers": "receivables.return",
    "refund_customers": "receivables.refund",
    "apply_customer_credit": "receivables.apply_credit",
    "service_credit_customers": "receivables.service_credit",
    "reverse_receivables": "receivables.reverse",
    "configure_finance": "finance.configure",
    "manage_accounts": "finance.accounts",
    "manage_periods": "finance.periods",
    "draft_journals": "finance.draft",
    "post_journals": "finance.post",
    "reverse_journals": "finance.reverse",
}
BOOTSTRAP_GRANTS.update(
    {
        f"{verb}_requisitions": f"purchasing.{verb}"
        for verb in ("read", "create", "manage", "approve", "configure")
    }
)


def page_schema(name, row):
    return inline_serializer(
        name,
        fields={
            "count": serializers.IntegerField(),
            "next": serializers.URLField(allow_null=True),
            "previous": serializers.URLField(allow_null=True),
            "results": row(many=True),
        },
    )


class CompanySummary(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    role = serializers.ChoiceField(choices=ROLE_CHOICES)


class TenantSummary(CompanySummary):
    companies = CompanySummary(many=True)


class SessionUser(serializers.Serializer):
    email = serializers.EmailField()
    name = serializers.CharField(allow_blank=True)


class SessionRead(serializers.Serializer):
    authenticated = serializers.BooleanField()
    user = SessionUser(allow_null=True)
    tenants = TenantSummary(many=True)
    deployment_mode = serializers.ChoiceField(choices=["saas", "standalone"])
    email_enabled = serializers.BooleanField()


class LoginRead(serializers.Serializer):
    authenticated = serializers.BooleanField()
    mfa_required = serializers.BooleanField()


class Brand(serializers.Serializer):
    display_name = serializers.CharField(max_length=80)
    accent = serializers.RegexField(r"^#[0-9a-fA-F]{6}$")


class Labels(serializers.Serializer):
    work_reference = serializers.CharField(max_length=50)
    customer = serializers.CharField(max_length=50)
    supplier = serializers.CharField(max_length=50)


class ConfigurationPayload(serializers.Serializer):
    brand = Brand()
    modules = serializers.ListField(child=serializers.CharField())
    labels = Labels()


class PublishedConfiguration(serializers.Serializer):
    version = serializers.IntegerField()
    requires_independent_review = serializers.BooleanField()
    payload = ConfigurationPayload()


class RevisionRead(serializers.Serializer):
    id = serializers.UUIDField()
    version = serializers.IntegerField()
    base_version = serializers.IntegerField()
    status = serializers.ChoiceField(choices=["draft", "published"])
    payload = ConfigurationPayload()
    created_at = serializers.DateTimeField()
    created_by = serializers.EmailField()
    prepared_by_me = serializers.BooleanField()
    published_at = serializers.DateTimeField(allow_null=True)


class RevisionHistory(serializers.Serializer):
    revisions = RevisionRead(many=True)
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)


class CompanyRead(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    currency = serializers.CharField()
    timezone = serializers.CharField()


class ModuleRead(serializers.Serializer):
    label = serializers.CharField()
    available = serializers.BooleanField()


class BootstrapRead(serializers.Serializer):
    tenant = inline_serializer(
        "TenantIdentity", fields={"id": serializers.UUIDField(), "name": serializers.CharField()}
    )
    company = CompanyRead()
    role = serializers.ChoiceField(choices=ROLE_CHOICES)
    permissions = inline_serializer(
        "WorkspaceGrants", fields={key: serializers.BooleanField() for key in BOOTSTRAP_GRANTS}
    )
    configuration = PublishedConfiguration()
    module_registry = serializers.DictField(child=ModuleRead())


class ActivityRead(serializers.Serializer):
    id = serializers.IntegerField()
    action = serializers.CharField()
    actor = serializers.EmailField()
    metadata = serializers.DictField()
    occurred_at = serializers.DateTimeField()


class AccountEventRead(serializers.Serializer):
    kind = serializers.ChoiceField(choices=AccountEvent.Kind.choices)
    occurred_at = serializers.DateTimeField()
    ip_address = serializers.IPAddressField(allow_null=True)
    user_agent = serializers.CharField(allow_blank=True)


class RoleRead(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    permissions = serializers.ListField(child=serializers.ChoiceField(choices=list(PERMISSIONS)))


class RoleDirectory(serializers.Serializer):
    permissions = serializers.DictField(child=serializers.CharField())
    roles = RoleRead(many=True)


class MemberRead(serializers.Serializer):
    id = serializers.IntegerField()
    email = serializers.EmailField()
    role = serializers.ChoiceField(choices=ROLE_CHOICES)
    custom_role_id = serializers.UUIDField(allow_null=True)
    is_active = serializers.BooleanField()


class InvitationRead(serializers.Serializer):
    id = serializers.UUIDField()
    email = serializers.EmailField()
    role = serializers.ChoiceField(choices=ROLE_CHOICES)
    expires_at = serializers.DateTimeField()
    accepted_at = serializers.DateTimeField(allow_null=True)
    revoked_at = serializers.DateTimeField(allow_null=True)


class InvitationCreated(serializers.Serializer):
    id = serializers.UUIDField()
    accept_path = serializers.CharField()
    expires_at = serializers.DateTimeField()


class SecurityRead(serializers.Serializer):
    enabled = serializers.BooleanField()
    recovery_codes_remaining = serializers.IntegerField()


class AuthenticatorSetup(serializers.Serializer):
    secret = serializers.CharField()
    uri = serializers.CharField()


class RecoveryCodesRead(serializers.Serializer):
    recovery_codes = serializers.ListField(child=serializers.CharField())
