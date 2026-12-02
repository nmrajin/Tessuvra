from decimal import Decimal

from django.db.models import F, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from masters.api import ERRORS, page_schema

from .api import CancelInput, ItemSnapshot, PartnerSnapshot, VersionInput
from .fulfillment import (
    cancel_order,
    issue_order,
    post_receipt,
    received,
    reverse_receipt,
    save_warehouse,
)
from .models import (
    GoodsReceipt,
    PurchaseOrder,
    PurchaseOrderLine,
    ReceiptLine,
    StockMovement,
    Warehouse,
)


class WarehouseInput(StrictInput, serializers.Serializer):
    code = serializers.RegexField(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", max_length=32)
    name = serializers.CharField(max_length=160)
    is_active = serializers.BooleanField(default=True)


class WarehouseUpdate(WarehouseInput):
    is_active = serializers.BooleanField()
    version = serializers.IntegerField(min_value=1)


class WarehouseRead(serializers.ModelSerializer):
    class Meta:
        model = Warehouse
        fields = ["id", "code", "name", "is_active", "version", "updated_at"]
        read_only_fields = fields


class PriceInput(StrictInput, serializers.Serializer):
    line_id = serializers.UUIDField()
    unit_price = serializers.DecimalField(max_digits=16, decimal_places=4, min_value=Decimal(0))


class OrderInput(VersionInput):
    requisition_id = serializers.UUIDField()
    supplier_id = serializers.UUIDField()
    prices = PriceInput(many=True, min_length=1, max_length=50)
    note = serializers.CharField(max_length=1000, allow_blank=True, default="")


class ReceiptQuantity(StrictInput, serializers.Serializer):
    line_id = serializers.UUIDField()
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal(".000001")
    )


class ReceiptInput(VersionInput):
    client_token = serializers.UUIDField()
    warehouse_id = serializers.UUIDField(allow_null=True, default=None)
    lines = ReceiptQuantity(many=True, min_length=1, max_length=50)
    note = serializers.CharField(max_length=1000, allow_blank=True, default="")


class ReverseInput(CancelInput):
    order_version = serializers.IntegerField(min_value=1)


class SupplierSnapshot(PartnerSnapshot):
    address = serializers.CharField(required=False)


class OrderSummary(serializers.ModelSerializer):
    supplier_snapshot = SupplierSnapshot(read_only=True)
    requisition_id = serializers.UUIDField(read_only=True)
    requisition_number = serializers.CharField(source="requisition.number", read_only=True)
    title = serializers.CharField(source="requisition.title", read_only=True)

    class Meta:
        model = PurchaseOrder
        fields = [
            "id",
            "number",
            "requisition_id",
            "requisition_number",
            "title",
            "supplier_snapshot",
            "currency",
            "total",
            "status",
            "version",
            "created_at",
        ]
        read_only_fields = fields


class OrderLineRead(serializers.ModelSerializer):
    snapshot = ItemSnapshot(read_only=True)
    received_quantity = serializers.SerializerMethodField()
    outstanding_quantity = serializers.SerializerMethodField()

    def get_received_quantity(self, obj) -> str:
        return format(self.context["received"].get(str(obj.pk), Decimal(0)), ".6f")

    def get_outstanding_quantity(self, obj) -> str:
        return format(obj.quantity - self.context["received"].get(str(obj.pk), Decimal(0)), ".6f")

    class Meta:
        model = PurchaseOrderLine
        fields = [
            "id",
            "position",
            "snapshot",
            "quantity",
            "unit_price",
            "amount",
            "received_quantity",
            "outstanding_quantity",
        ]
        read_only_fields = fields


class ReceiptLineRead(serializers.ModelSerializer):
    order_line_id = serializers.UUIDField(read_only=True)
    item_code = serializers.CharField(source="order_line.snapshot.item_code", read_only=True)
    unit_code = serializers.CharField(source="order_line.snapshot.unit_code", read_only=True)

    class Meta:
        model = ReceiptLine
        fields = ["id", "order_line_id", "item_code", "unit_code", "quantity"]
        read_only_fields = fields


class ReceiptRead(serializers.ModelSerializer):
    warehouse_id = serializers.UUIDField(read_only=True, allow_null=True)
    warehouse_code = serializers.CharField(source="warehouse.code", read_only=True, allow_null=True)
    created_by = serializers.EmailField(source="created_by.email", read_only=True)
    reversed_by = serializers.EmailField(
        source="reversed_by.email", read_only=True, allow_null=True
    )
    lines = ReceiptLineRead(many=True, read_only=True)

    class Meta:
        model = GoodsReceipt
        fields = [
            "id",
            "number",
            "warehouse_id",
            "warehouse_code",
            "note",
            "created_by",
            "created_at",
            "reversed_by",
            "reversed_at",
            "reversal_reason",
            "version",
            "lines",
        ]
        read_only_fields = fields


class OrderRead(OrderSummary):
    lines = OrderLineRead(many=True, read_only=True)
    receipt_count = serializers.IntegerField(source="receipts.count", read_only=True)
    active_receipt_count = serializers.SerializerMethodField()

    def get_active_receipt_count(self, obj) -> int:
        return obj.receipts.filter(reversed_at__isnull=True).count()

    created_by = serializers.EmailField(source="created_by.email", read_only=True)

    class Meta(OrderSummary.Meta):
        fields = [
            *OrderSummary.Meta.fields,
            "note",
            "cancellation_reason",
            "created_by",
            "lines",
            "receipt_count",
            "active_receipt_count",
        ]
        read_only_fields = fields


class StockBalanceRead(serializers.Serializer):
    warehouse_id = serializers.UUIDField()
    warehouse_code = serializers.CharField(source="warehouse__code")
    item_id = serializers.UUIDField()
    item_code = serializers.CharField(source="item__code")
    item_name = serializers.CharField(source="item__name")
    unit_code = serializers.CharField(source="unit__code")
    quantity = serializers.DecimalField(max_digits=38, decimal_places=6)
    reserved_quantity = serializers.DecimalField(max_digits=38, decimal_places=6)
    available_quantity = serializers.DecimalField(max_digits=38, decimal_places=6)


class MovementRead(serializers.ModelSerializer):
    warehouse_code = serializers.CharField(source="warehouse.code", read_only=True)
    item_code = serializers.CharField(source="item.code", read_only=True)
    unit_code = serializers.CharField(source="unit.code", read_only=True)
    receipt_number = serializers.CharField(
        source="receipt_line.receipt.number", read_only=True, allow_null=True
    )
    stock_document_id = serializers.UUIDField(
        source="document_line.document_id", read_only=True, allow_null=True
    )
    stock_document_number = serializers.CharField(
        source="document_line.document.number", read_only=True, allow_null=True
    )
    actor = serializers.EmailField(source="actor.email", read_only=True)

    class Meta:
        model = StockMovement
        fields = [
            "id",
            "warehouse_code",
            "item_code",
            "unit_code",
            "receipt_number",
            "stock_document_id",
            "stock_document_number",
            "kind",
            "quantity",
            "actor",
            "occurred_at",
        ]
        read_only_fields = fields


class ListQuery(StrictInput, serializers.Serializer):
    search = serializers.CharField(max_length=100, allow_blank=True, required=False)
    page = serializers.IntegerField(min_value=1, required=False)


class WarehouseQuery(ListQuery):
    active = serializers.BooleanField(required=False)


class StockQuery(ListQuery):
    warehouse_id = serializers.UUIDField(required=False)
    item_id = serializers.UUIDField(required=False)


def params(serializer, request):
    data = serializer(data=request.query_params.dict())
    data.is_valid(raise_exception=True)
    return data.validated_data


def inputs(serializer, request):
    data = serializer(data=request.data)
    data.is_valid(raise_exception=True)
    return dict(data.validated_data)


def paginate(request, rows, serializer):
    paginator = PageNumberPagination()
    page = paginator.paginate_queryset(rows, request)
    return paginator.get_paginated_response(serializer(page, many=True).data)


def orders(company_id):
    return PurchaseOrder.objects.filter(company_id=company_id).select_related("requisition")


def detail(row):
    return OrderRead(row, context={"received": received(row)}).data


class WarehouseList(TenantAPIView):
    @extend_schema(
        operation_id="warehouses_list",
        parameters=[WarehouseQuery],
        responses={200: page_schema("WarehousePage", WarehouseRead), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "inventory.read")
        query = params(WarehouseQuery, request)
        rows = Warehouse.objects.filter(company_id=company_id)
        if "active" in query:
            rows = rows.filter(is_active=query["active"])
        if search := query.get("search"):
            rows = rows.filter(Q(code__icontains=search) | Q(name__icontains=search))
        return paginate(request, rows, WarehouseRead)

    @extend_schema(
        operation_id="warehouses_create",
        request=WarehouseInput,
        responses={201: WarehouseRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "inventory.manage")
        return Response(
            WarehouseRead(
                save_warehouse(request.user, company_id, inputs(WarehouseInput, request))
            ).data,
            status=201,
        )


class WarehouseDetail(TenantAPIView):
    @extend_schema(
        operation_id="warehouses_update",
        request=WarehouseUpdate,
        responses={200: WarehouseRead, **ERRORS},
    )
    def put(self, request, company_id, record_id):
        require_permission(request.user, company_id, "inventory.manage")
        data = inputs(WarehouseUpdate, request)
        version = data.pop("version")
        return Response(
            WarehouseRead(save_warehouse(request.user, company_id, data, record_id, version)).data
        )


def order_list_rows(company_id, query):
    """Shared by the JSON list and its CSV export so the two cannot drift."""
    rows = orders(company_id)
    if search := query.get("search"):
        rows = rows.filter(Q(number__icontains=search) | Q(requisition__title__icontains=search))
    return rows


class OrderList(TenantAPIView):
    @extend_schema(
        operation_id="purchase_orders_list",
        parameters=[ListQuery],
        responses={200: page_schema("PurchaseOrderPage", OrderSummary), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "purchasing.read")
        query = params(ListQuery, request)
        return paginate(request, order_list_rows(company_id, query), OrderSummary)

    @extend_schema(
        operation_id="purchase_orders_issue",
        request=OrderInput,
        responses={201: OrderRead, 200: OrderRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "purchasing.order")
        data = inputs(OrderInput, request)
        row, created = issue_order(request.user, company_id, **data)
        return Response(detail(orders(company_id).get(pk=row.pk)), status=201 if created else 200)


class OrderDetail(TenantAPIView):
    @extend_schema(operation_id="purchase_orders_retrieve", responses={200: OrderRead, **ERRORS})
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, "purchasing.read")
        row = get_object_or_404(orders(company_id).prefetch_related("lines"), pk=record_id)
        return Response(detail(row))


class OrderCancel(TenantAPIView):
    @extend_schema(
        operation_id="purchase_orders_cancel",
        request=CancelInput,
        responses={200: OrderSummary, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "purchasing.order")
        data = inputs(CancelInput, request)
        row = cancel_order(request.user, company_id, record_id, data["version"], data["note"])
        return Response(OrderSummary(row).data)


class ReceiptPost(TenantAPIView):
    @extend_schema(
        operation_id="purchase_receipts_list",
        parameters=[ListQuery],
        responses={200: page_schema("ReceiptPage", ReceiptRead), **ERRORS},
    )
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, "purchasing.read")
        params(ListQuery, request)
        order = get_object_or_404(PurchaseOrder.objects, company_id=company_id, pk=record_id)
        rows = (
            GoodsReceipt.objects.filter(order=order)
            .select_related("warehouse", "created_by", "reversed_by")
            .prefetch_related("lines__order_line")
            .order_by("-created_at", "id")
        )
        return paginate(request, rows, ReceiptRead)

    @extend_schema(
        operation_id="purchase_receipts_post",
        request=ReceiptInput,
        responses={201: ReceiptRead, 200: ReceiptRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "purchasing.receive")
        row, created = post_receipt(
            request.user, company_id, record_id, **inputs(ReceiptInput, request)
        )
        return Response(ReceiptRead(row).data, status=201 if created else 200)


class ReceiptReverse(TenantAPIView):
    @extend_schema(
        operation_id="purchase_receipts_reverse",
        request=ReverseInput,
        responses={200: ReceiptRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "purchasing.reverse")
        row = reverse_receipt(request.user, company_id, record_id, **inputs(ReverseInput, request))
        return Response(ReceiptRead(row).data)


def stock_balance_rows(company_id, query):
    """Shared by the JSON report and its CSV export so the two cannot drift."""
    from sales.models import SalesFulfillmentLine, SalesReservation
    from sales.reservations import active_holds_q

    rows = StockMovement.objects.filter(company_id=company_id)
    for field in ["warehouse_id", "item_id"]:
        if field in query:
            rows = rows.filter(**{field: query[field]})
    if search := query.get("search"):
        rows = rows.filter(Q(item__code__icontains=search) | Q(item__name__icontains=search))
    reserved = (
        SalesReservation.objects.filter(
            company_id=company_id,
            warehouse_id=OuterRef("warehouse_id"),
            order_line__item_id=OuterRef("item_id"),
        )
        .filter(active_holds_q())
        .order_by()
        .values("warehouse_id")
        .annotate(total=Sum("quantity"))
        .values("total")
    )
    consumed = (
        SalesFulfillmentLine.objects.filter(
            company_id=company_id,
            fulfillment__status="posted",
            reservation__isnull=False,
            reservation__warehouse_id=OuterRef("warehouse_id"),
            order_line__item_id=OuterRef("item_id"),
        )
        .filter(active_holds_q("reservation__"))
        .order_by()
        .values("reservation__warehouse_id")
        .annotate(total=Sum("reserved_quantity"))
        .values("total")
    )
    rows = (
        rows.order_by()
        .values(
            "warehouse_id",
            "warehouse__code",
            "item_id",
            "item__code",
            "item__name",
            "unit__code",
        )
        .annotate(
            quantity=Sum("quantity"),
            reserved_quantity=Coalesce(Subquery(reserved), Decimal(0))
            - Coalesce(Subquery(consumed), Decimal(0)),
        )
        .annotate(available_quantity=F("quantity") - F("reserved_quantity"))
        .order_by("warehouse__code", "item__code", "item_id")
    )
    return rows


class StockBalances(TenantAPIView):
    @extend_schema(
        operation_id="stock_balances_list",
        parameters=[StockQuery],
        responses={200: page_schema("StockBalancePage", StockBalanceRead), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "inventory.read")
        query = params(StockQuery, request)
        return paginate(request, stock_balance_rows(company_id, query), StockBalanceRead)


class StockLedger(TenantAPIView):
    @extend_schema(
        operation_id="stock_movements_list",
        parameters=[StockQuery],
        responses={200: page_schema("StockMovementPage", MovementRead), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "inventory.read")
        query = params(StockQuery, request)
        rows = StockMovement.objects.filter(company_id=company_id).select_related(
            "warehouse", "item", "unit", "actor", "receipt_line__receipt", "document_line__document"
        )
        for field in ["warehouse_id", "item_id"]:
            if field in query:
                rows = rows.filter(**{field: query[field]})
        if search := query.get("search"):
            rows = rows.filter(Q(item__code__icontains=search) | Q(item__name__icontains=search))
        return paginate(request, rows, MovementRead)
