from django import forms
from django.contrib import admin

from foundation.admin import CompanyScopedAdmin, tenant_redirect

from .fulfillment import save_warehouse
from .models import (
    ApprovalPolicy,
    GoodsReceipt,
    PurchaseOrder,
    Requisition,
    StockDocument,
    StockMovement,
    Warehouse,
)
from .services import eligible_approvers, save_policy


class PolicyForm(forms.ModelForm):
    expected_version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    approvers = forms.MultipleChoiceField()

    class Meta:
        model = ApprovalPolicy
        fields = ["company", "approvers", "required_approvals", "expected_version"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        company_id = (
            self.instance.company_id or self.data.get("company") or self.initial.get("company")
        )
        # Choices never span companies; service revalidates current grants under the company lock.
        try:
            users = eligible_approvers(company_id) if company_id else []
        except (ValueError, forms.ValidationError):
            users = []
        self.fields["approvers"].choices = [(str(user.pk), user.email) for user in users]
        self.initial["approvers"] = self.instance.approver_ids
        self.initial["expected_version"] = (
            self.instance.version if self.instance.pk and not self.instance._state.adding else 0
        )


@admin.register(ApprovalPolicy)
class PolicyAdmin(CompanyScopedAdmin):
    action_permission = "purchasing.configure"
    form = PolicyForm
    list_display = ["company", "required_approvals", "version", "updated_at"]

    def get_changeform_initial_data(self, request):
        data = super().get_changeform_initial_data(request)
        data.setdefault("company", self.company_ids(request).first())
        return data

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_view_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        return ["company"] if obj else []

    def save_model(self, request, obj, form, change):
        record = save_policy(
            request.user,
            obj.company_id,
            form.cleaned_data["approvers"],
            form.cleaned_data["required_approvals"],
            form.cleaned_data["expected_version"],
        )
        obj.__dict__.update(record.__dict__)

    def response_change(self, request, obj):
        return tenant_redirect(super().response_change(request, obj), request)


@admin.register(Requisition)
class RequisitionAdmin(CompanyScopedAdmin):
    action_permission = "purchasing.read"
    list_display = ["number", "title", "company", "status", "created_by", "version"]
    list_filter = ["status"]
    search_fields = ["number", "title"]
    fields = [
        "company",
        "number",
        "title",
        "purpose",
        "needed_by",
        "status",
        "version",
        "supplier_snapshot",
        "work_snapshot",
        "policy_snapshot",
        "created_by",
        "submitted_by",
        "submitted_at",
        "workspace",
    ]
    readonly_fields = fields

    @admin.display(description="Document workspace")
    def workspace(self, obj):
        from django.utils.html import format_html

        return format_html(
            '<a href="/tenants/{}/companies/{}/requisitions/{}">Open requisition</a>',
            obj.tenant_id,
            obj.company_id,
            obj.pk,
        )


class WarehouseForm(forms.ModelForm):
    expected_version = forms.IntegerField(min_value=1, required=False, widget=forms.HiddenInput)

    class Meta:
        model = Warehouse
        fields = ["company", "code", "name", "is_active", "expected_version"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance._state.adding:
            self.fields["expected_version"].required = True
            self.initial["expected_version"] = self.instance.version


@admin.register(Warehouse)
class WarehouseAdmin(CompanyScopedAdmin):
    action_permission = "inventory.manage"
    form = WarehouseForm
    list_display = ["code", "name", "company", "is_active", "version"]

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_view_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        return ["company", "code"] if obj else []

    def save_model(self, request, obj, form, change):
        row = save_warehouse(
            request.user,
            obj.company_id,
            {"code": obj.code, "name": obj.name, "is_active": obj.is_active},
            obj.pk if change else None,
            form.cleaned_data.get("expected_version"),
        )
        obj.__dict__.update(row.__dict__)

    def response_change(self, request, obj):
        return tenant_redirect(super().response_change(request, obj), request)


class FulfillmentReadOnly(CompanyScopedAdmin):
    action_permission = "purchasing.read"

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(FulfillmentReadOnly):
    list_display = ["number", "company", "status", "total", "currency", "version"]


@admin.register(GoodsReceipt)
class GoodsReceiptAdmin(FulfillmentReadOnly):
    list_display = ["number", "company", "order", "created_at", "reversed_at"]


@admin.register(StockMovement)
class StockMovementAdmin(FulfillmentReadOnly):
    action_permission = "inventory.read"
    list_display = ["company", "warehouse", "item", "quantity", "kind", "occurred_at"]


@admin.register(StockDocument)
class StockDocumentAdmin(FulfillmentReadOnly):
    action_permission = "inventory.read"
    list_display = ["number", "company", "kind", "created_at", "reversed_at"]
    search_fields = ["number", "reference"]
    list_filter = ["kind"]

    def get_readonly_fields(self, request, obj=None):
        return [*super().get_readonly_fields(request, obj), "workspace"]

    @admin.display(description="Stock workspace")
    def workspace(self, obj):
        from django.utils.html import format_html

        return format_html(
            '<a href="/tenants/{}/companies/{}/stock-documents/{}">Open stock document</a>',
            obj.tenant_id,
            obj.company_id,
            obj.pk,
        )
