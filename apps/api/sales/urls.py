from django.urls import path

from .api import (
    SalesFulfillmentList,
    SalesFulfillmentReverse,
    SalesOrderCancel,
    SalesOrderDetail,
    SalesOrderList,
)

prefix = "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/sales-orders/"
urlpatterns = [
    path(prefix, SalesOrderList.as_view()),
    path(prefix + "<uuid:record_id>/", SalesOrderDetail.as_view()),
    path(prefix + "<uuid:record_id>/cancel/", SalesOrderCancel.as_view()),
    path(prefix + "<uuid:record_id>/fulfillments/", SalesFulfillmentList.as_view()),
    path(
        prefix + "<uuid:record_id>/fulfillments/<uuid:fulfillment_id>/reverse/",
        SalesFulfillmentReverse.as_view(),
    ),
]
