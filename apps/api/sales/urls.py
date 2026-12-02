from django.urls import path

from .api import (
    SalesFulfillmentList,
    SalesFulfillmentReverse,
    SalesOrderCancel,
    SalesOrderDetail,
    SalesOrderList,
    SalesReservationAllocate,
    SalesReservationList,
    SalesReservationRelease,
)
from .exports import SalesOrdersExport

prefix = "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/sales-orders/"
urlpatterns = [
    path(prefix, SalesOrderList.as_view()),
    path(prefix + "export/", SalesOrdersExport.as_view()),
    path(prefix + "<uuid:record_id>/", SalesOrderDetail.as_view()),
    path(prefix + "<uuid:record_id>/cancel/", SalesOrderCancel.as_view()),
    path(prefix + "<uuid:record_id>/fulfillments/", SalesFulfillmentList.as_view()),
    path(prefix + "<uuid:record_id>/reservations/", SalesReservationList.as_view()),
    path(
        prefix + "<uuid:record_id>/reservations/allocate/",
        SalesReservationAllocate.as_view(),
    ),
    path(
        prefix + "<uuid:record_id>/reservations/<uuid:reservation_id>/release/",
        SalesReservationRelease.as_view(),
    ),
    path(
        prefix + "<uuid:record_id>/fulfillments/<uuid:fulfillment_id>/reverse/",
        SalesFulfillmentReverse.as_view(),
    ),
]
