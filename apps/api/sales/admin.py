from django.contrib import admin
from django.utils.html import format_html

from foundation.admin import CompanyScopedAdmin

from .models import SalesFulfillment, SalesOrder


@admin.register(SalesOrder)
class SalesOrderAdmin(CompanyScopedAdmin):
    action_permission = "sales.read"
    list_display = ["number", "company", "status", "created_at", "total"]
    search_fields = ["number", "reference"]
    exclude = ("client_token", "creation_hash")

    def get_queryset(self, request):
        return super().get_queryset(request).exclude(status=SalesOrder.Status.BUILDING)

    def get_readonly_fields(self, request, obj=None):
        return [
            field.name
            for field in self.model._meta.fields
            if field.name not in {"client_token", "creation_hash"}
        ] + ["workspace"]

    @admin.display(description="Sales workspace")
    def workspace(self, obj):
        return format_html(
            '<a href="/tenants/{}/companies/{}/sales-orders?order={}">Open sales order</a>',
            obj.tenant_id,
            obj.company_id,
            obj.pk,
        )


@admin.register(SalesFulfillment)
class SalesFulfillmentAdmin(CompanyScopedAdmin):
    action_permission = "sales.read"
    list_display = ["number", "company", "status", "created_at"]
    search_fields = ["number", "order__number"]
    fields = [
        "number",
        "company",
        "status",
        "warehouse",
        "stock_document",
        "note",
        "created_by",
        "created_at",
        "reversed_by",
        "reversed_at",
        "reversal_reason",
        "workspace",
    ]
    readonly_fields = fields

    def get_queryset(self, request):
        return super().get_queryset(request).exclude(status=SalesFulfillment.Status.BUILDING)

    @admin.display(description="Sales workspace")
    def workspace(self, obj):
        return format_html(
            '<a href="/tenants/{}/companies/{}/sales-orders?order={}">Open sales order</a>',
            obj.tenant_id,
            obj.company_id,
            obj.order_id,
        )
