from decimal import Decimal

from django.db.models import BooleanField, Case, ExpressionWrapper, F, Q, When
from django.db.models.functions import Now
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView
from foundation.schema import ERRORS, PAGE_PARAMETER, SEARCH_PARAMETER, page_schema

from .models import (
    SalesFulfillment,
    SalesFulfillmentLine,
    SalesOrder,
    SalesOrderLine,
    SalesReservation,
)
from .reservations import (
    active_holds_q,
    allocate,
    release,
    reservation_quantities,
    reserve,
)
from .services import cancel, confirm, fulfill, fulfilled_quantities, reverse_fulfillment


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


class FulfillmentLineInput(StrictInput, serializers.Serializer):
    order_line_id = serializers.UUIDField()
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal(".000001")
    )


class FulfillmentInput(StrictInput, serializers.Serializer):
    version = serializers.IntegerField(min_value=1)
    client_token = serializers.UUIDField()
    warehouse_id = serializers.UUIDField(allow_null=True, default=None)
    note = serializers.CharField(max_length=1000, allow_blank=True, default="")
    lines = FulfillmentLineInput(many=True, min_length=1, max_length=50)


class FulfillmentReverseInput(StrictInput, serializers.Serializer):
    reason = serializers.CharField(max_length=1000)


class ReservationInput(FulfillmentLineInput):
    warehouse_id = serializers.UUIDField()
    client_token = serializers.UUIDField()
    expires_at = serializers.DateTimeField(required=False, allow_null=True)


class AllocationInput(StrictInput, serializers.Serializer):
    order_line_id = serializers.UUIDField()
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal(".000001")
    )
    allocation_token = serializers.UUIDField()
    expires_at = serializers.DateTimeField(required=False, allow_null=True)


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
    fulfilled_quantity = serializers.DecimalField(max_digits=18, decimal_places=6, read_only=True)
    remaining_quantity = serializers.DecimalField(max_digits=18, decimal_places=6, read_only=True)

    class Meta:
        model = SalesOrderLine
        fields = [
            "id",
            "position",
            "quantity",
            "unit_price",
            "amount",
            "snapshot",
            "fulfilled_quantity",
            "remaining_quantity",
        ]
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
    totals = fulfilled_quantities(order)
    for line in order.lines.all():
        line.fulfilled_quantity = totals.get(line.pk, Decimal(0))
        line.remaining_quantity = (
            line.quantity - line.fulfilled_quantity
            if order.status == SalesOrder.Status.CONFIRMED
            else Decimal(0)
        )
    return SalesOrderRead(order).data


def order_list_rows(company_id, search):
    """Shared by the JSON list and its CSV export so the two cannot drift."""
    orders = rows(company_id)
    if search:
        orders = orders.filter(
            Q(number__icontains=search)
            | Q(reference__icontains=search)
            | Q(customer_snapshot__name__icontains=search)
        )
    return orders


def list_search(request):
    return request.query_params.get("search", "").strip()[:100]


class SalesOrderList(TenantAPIView):
    @extend_schema(
        operation_id="sales_orders_list",
        parameters=[PAGE_PARAMETER, SEARCH_PARAMETER],
        responses={200: page_schema("SalesOrderPage", SalesOrderSummary), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "sales.read")
        orders = order_list_rows(company_id, list_search(request))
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


class FulfillmentLineRead(serializers.ModelSerializer):
    order_line_id = serializers.UUIDField(read_only=True)
    snapshot = SalesItemSnapshot(source="order_line.snapshot", read_only=True)

    class Meta:
        model = SalesFulfillmentLine
        fields = ["order_line_id", "quantity", "reserved_quantity", "snapshot"]
        read_only_fields = fields


class FulfillmentRead(serializers.ModelSerializer):
    status = serializers.ChoiceField(choices=["posted", "reversed"], read_only=True)
    warehouse_code = serializers.CharField(source="warehouse.code", read_only=True, allow_null=True)
    stock_document_id = serializers.UUIDField(read_only=True, allow_null=True)
    stock_document_number = serializers.CharField(
        source="stock_document.number", read_only=True, allow_null=True
    )
    created_by = serializers.EmailField(source="created_by.email", read_only=True)
    reversed_by = serializers.EmailField(
        source="reversed_by.email", read_only=True, allow_null=True
    )
    lines = FulfillmentLineRead(many=True, read_only=True)

    class Meta:
        model = SalesFulfillment
        fields = [
            "id",
            "number",
            "status",
            "note",
            "warehouse_code",
            "stock_document_id",
            "stock_document_number",
            "created_at",
            "created_by",
            "reversed_at",
            "reversed_by",
            "reversal_reason",
            "lines",
        ]
        read_only_fields = fields


def fulfillments(company_id, order_id):
    return (
        SalesFulfillment.objects.filter(company_id=company_id, order_id=order_id)
        .exclude(status=SalesFulfillment.Status.BUILDING)
        .select_related("warehouse", "stock_document", "created_by", "reversed_by")
        .prefetch_related("lines__order_line")
    )


class SalesFulfillmentList(TenantAPIView):
    @extend_schema(
        operation_id="sales_fulfillment_list",
        parameters=[PAGE_PARAMETER],
        responses={200: page_schema("SalesFulfillmentPage", FulfillmentRead), **ERRORS},
    )
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, "sales.read")
        get_object_or_404(rows(company_id), pk=record_id)
        pager = PageNumberPagination()
        page = pager.paginate_queryset(fulfillments(company_id, record_id), request)
        return pager.get_paginated_response(FulfillmentRead(page, many=True).data)

    @extend_schema(
        operation_id="sales_fulfillment_post",
        request=FulfillmentInput,
        responses={201: FulfillmentRead, 200: FulfillmentRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "sales.fulfill")
        data = FulfillmentInput(data=request.data)
        data.is_valid(raise_exception=True)
        row, created = fulfill(request.user, company_id, record_id, **data.validated_data)
        row = fulfillments(company_id, record_id).get(pk=row.pk)
        return Response(FulfillmentRead(row).data, status=201 if created else 200)


class SalesFulfillmentReverse(TenantAPIView):
    @extend_schema(
        operation_id="sales_fulfillment_reverse",
        request=FulfillmentReverseInput,
        responses={200: FulfillmentRead, **ERRORS},
    )
    def post(self, request, company_id, record_id, fulfillment_id):
        require_permission(request.user, company_id, "sales.reverse")
        data = FulfillmentReverseInput(data=request.data)
        data.is_valid(raise_exception=True)
        row = reverse_fulfillment(
            request.user, company_id, record_id, fulfillment_id, **data.validated_data
        )
        row = fulfillments(company_id, record_id).get(pk=row.pk)
        return Response(FulfillmentRead(row).data)


class ReservationRead(serializers.ModelSerializer):
    order_line_id = serializers.UUIDField(read_only=True)
    warehouse_id = serializers.UUIDField(read_only=True)
    warehouse_code = serializers.CharField(source="warehouse.code", read_only=True)
    item_code = serializers.CharField(source="order_line.snapshot.item_code", read_only=True)
    unit_code = serializers.CharField(source="order_line.snapshot.unit_code", read_only=True)
    consumed_quantity = serializers.DecimalField(
        source="consumed", max_digits=18, decimal_places=6, read_only=True
    )
    held_quantity = serializers.DecimalField(max_digits=18, decimal_places=6, read_only=True)
    expired = serializers.BooleanField(source="is_expired", read_only=True)
    created_by = serializers.EmailField(source="created_by.email", read_only=True)
    released_by = serializers.EmailField(
        source="released_by.email", read_only=True, allow_null=True
    )

    class Meta:
        model = SalesReservation
        fields = [
            "id",
            "order_line_id",
            "warehouse_id",
            "warehouse_code",
            "item_code",
            "unit_code",
            "quantity",
            "allocation_token",
            "consumed_quantity",
            "held_quantity",
            "expires_at",
            "expired",
            "created_by",
            "created_at",
            "released_at",
            "released_by",
            "release_reason",
        ]
        read_only_fields = fields


def reservations(company_id, order_id):
    rows = SalesReservation.objects.filter(
        company_id=company_id, order_line__order_id=order_id
    ).select_related("order_line", "warehouse", "created_by", "released_by")
    return (
        reservation_quantities(rows)
        .annotate(
            held_quantity=Case(
                When(active_holds_q(), then=F("held")),
                default=Decimal(0),
            ),
            is_expired=ExpressionWrapper(
                Q(released_at__isnull=True, expires_at__isnull=False, expires_at__lte=Now()),
                output_field=BooleanField(),
            ),
        )
        .order_by("-created_at", "id")
    )


class SalesReservationList(TenantAPIView):
    @extend_schema(
        operation_id="sales_reservations_list",
        parameters=[PAGE_PARAMETER],
        responses={200: page_schema("SalesReservationPage", ReservationRead), **ERRORS},
    )
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, "sales.read")
        require_permission(request.user, company_id, "inventory.read")
        get_object_or_404(rows(company_id), pk=record_id)
        pager = PageNumberPagination()
        page = pager.paginate_queryset(reservations(company_id, record_id), request)
        return pager.get_paginated_response(ReservationRead(page, many=True).data)

    @extend_schema(
        operation_id="sales_reservations_create",
        request=ReservationInput,
        responses={201: ReservationRead, 200: ReservationRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        data = ReservationInput(data=request.data)
        data.is_valid(raise_exception=True)
        row, created = reserve(request.user, company_id, record_id, **data.validated_data)
        payload = ReservationRead(reservations(company_id, record_id).get(pk=row.pk)).data
        return Response(payload, status=201 if created else 200)


class AllocationRead(serializers.Serializer):
    results = ReservationRead(many=True, read_only=True)


class SalesReservationAllocate(TenantAPIView):
    @extend_schema(
        operation_id="sales_reservations_allocate",
        request=AllocationInput,
        responses={201: AllocationRead, 200: AllocationRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        data = AllocationInput(data=request.data)
        data.is_valid(raise_exception=True)
        created, fresh = allocate(request.user, company_id, record_id, **data.validated_data)
        found = {
            row.pk: row
            for row in reservations(company_id, record_id).filter(
                pk__in=[row.pk for row in created]
            )
        }
        payload = {"results": ReservationRead([found[row.pk] for row in created], many=True).data}
        return Response(payload, status=201 if fresh else 200)


class SalesReservationRelease(TenantAPIView):
    @extend_schema(
        operation_id="sales_reservations_release",
        request=FulfillmentReverseInput,
        responses={200: ReservationRead, **ERRORS},
    )
    def post(self, request, company_id, record_id, reservation_id):
        data = FulfillmentReverseInput(data=request.data)
        data.is_valid(raise_exception=True)
        row = release(request.user, company_id, record_id, reservation_id, **data.validated_data)
        return Response(ReservationRead(reservations(company_id, record_id).get(pk=row.pk)).data)
