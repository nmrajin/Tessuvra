from django.urls import path

from .api import ItemDetail, ItemList, PartnerDetail, PartnerList, UnitDetail, UnitList

prefix = "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/"
urlpatterns = [
    path(prefix + "units/", UnitList.as_view()),
    path(prefix + "units/<uuid:record_id>/", UnitDetail.as_view()),
    path(prefix + "items/", ItemList.as_view()),
    path(prefix + "items/<uuid:record_id>/", ItemDetail.as_view()),
    path(prefix + "partners/", PartnerList.as_view()),
    path(prefix + "partners/<uuid:record_id>/", PartnerDetail.as_view()),
]
