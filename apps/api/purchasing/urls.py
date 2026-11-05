from django.urls import path

from .api import (
    CancelView,
    DecisionView,
    PolicyView,
    RequisitionDetail,
    RequisitionList,
    SubmitView,
)

prefix = "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/"
urlpatterns = [
    path(prefix + "requisition-policy/", PolicyView.as_view()),
    path(prefix + "requisitions/", RequisitionList.as_view()),
    path(prefix + "requisitions/<uuid:record_id>/", RequisitionDetail.as_view()),
    path(prefix + "requisitions/<uuid:record_id>/submit/", SubmitView.as_view()),
    path(prefix + "requisitions/<uuid:record_id>/decide/", DecisionView.as_view()),
    path(prefix + "requisitions/<uuid:record_id>/cancel/", CancelView.as_view()),
]
