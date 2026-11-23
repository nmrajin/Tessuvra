from decimal import Decimal

from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from foundation.schema import ERRORS, PAGE_PARAMETER, SEARCH_PARAMETER, page_schema

from .models import SalesOrder, SalesOrderLine
from .services import cancel, confirm


class SalesLineInput(StrictInput, serializers.Serializer):
    item_id = serializers.UUIDField()
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal(".000001")
    )
    unit_price = serializers.DecimalField(max_digits=16, decimal_places=4, min_value=Decimal(0))


class SalesOrderInput(StrictInput, serializers.Serializer):
    customer_id = serializers.UUIDField()
    client_token = serializers.UUIDField()
    reference = serializers.CharField(max_length=100, allow_blank=True, default="")
    note = serializers.CharField(max_length=1000, allow_blank=True, default="")
    lines = SalesLineInput(many=True, min_length=1, max_length=50)


class SalesCancelInput(StrictInput, serializers.Serializer):
    version = serializers.IntegerField(min_value=1)
    reason = serializers.CharField(max_length=1000)


class CustomerSnapshot(serializers.Serializer):
    code = serializers.CharField()
    name = serializers.CharField()
    address = serializers.CharField(allow_blank=True)


class SalesItemSnapshot(serializers.Serializer):
    item_code = serializers.CharField()
    item_name = serializers.CharField()
    unit_code = serializers.CharField()
    kind = serializers.CharField()


class SalesOrderSummary(serializers.ModelSerializer):
    customer_snapshot = CustomerSnapshot(read_only=True)
    status = serializers.ChoiceField(choices=["confirmed", "cancelled"], read_only=True)

    class Meta:
        model = SalesOrder
        fields = [
            "id",
            "number",
            "customer_snapshot",
            "currency",
            "total",
            "reference",
            "status",
            "version",
            "created_at",
        ]
        read_only_fields = fields


class SalesLineRead(serializers.ModelSerializer):
    snapshot = SalesItemSnapshot(read_only=True)

    class Meta:
        model = SalesOrderLine
        fields = ["id", "position", "quantity", "unit_price", "amount", "snapshot"]
        read_only_fields = fields


class SalesOrderRead(SalesOrderSummary):
    lines = SalesLineRead(many=True, read_only=True)
    created_by = serializers.EmailField(source="created_by.email", read_only=True)
    cancelled_by = serializers.EmailField(
        source="cancelled_by.email", read_only=True, allow_null=True
    )

    class Meta(SalesOrderSummary.Meta):
        fields = [
            *SalesOrderSummary.Meta.fields,
            "created_by",
            "cancelled_by",
            "cancelled_at",
            "note",
            "cancellation_reason",
            "lines",
        ]
        read_only_fields = fields


def rows(company_id):
    return SalesOrder.objects.filter(company_id=company_id).exclude(
        status=SalesOrder.Status.BUILDING
    )


def details(company_id, record_id):
    order = get_object_or_404(
        rows(company_id).select_related("created_by", "cancelled_by").prefetch_related("lines"),
        pk=record_id,
    )
    return SalesOrderRead(order).data


class SalesOrderList(TenantAPIView):
    @extend_schema(
        operation_id="sales_orders_list",
        parameters=[PAGE_PARAMETER, SEARCH_PARAMETER],
        responses={200: page_schema("SalesOrderPage", SalesOrderSummary), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "sales.read")
        orders = rows(company_id)
        if search := request.query_params.get("search", "").strip()[:100]:
            orders = orders.filter(
                Q(number__icontains=search)
                | Q(reference__icontains=search)
                | Q(customer_snapshot__name__icontains=search)
            )
        pager = PageNumberPagination()
        page = pager.paginate_queryset(orders, request)
        return pager.get_paginated_response(SalesOrderSummary(page, many=True).data)

    @extend_schema(
        operation_id="sales_orders_confirm",
        request=SalesOrderInput,
        responses={201: SalesOrderRead, 200: SalesOrderRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "sales.order")
        data = SalesOrderInput(data=request.data)
        data.is_valid(raise_exception=True)
        order, created = confirm(request.user, company_id, **data.validated_data)
        return Response(details(company_id, order.pk), status=201 if created else 200)


class SalesOrderDetail(TenantAPIView):
    @extend_schema(operation_id="sales_orders_read", responses={200: SalesOrderRead, **ERRORS})
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, "sales.read")
        return Response(details(company_id, record_id))


class SalesOrderCancel(TenantAPIView):
    @extend_schema(
        operation_id="sales_orders_cancel",
        request=SalesCancelInput,
        responses={200: SalesOrderRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "sales.cancel")
        data = SalesCancelInput(data=request.data)
        data.is_valid(raise_exception=True)
        cancel(request.user, company_id, record_id, **data.validated_data)
        return Response(details(company_id, record_id))
