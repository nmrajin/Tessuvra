from django.urls import path

from .api import ItemDetail, ItemList, PartnerDetail, PartnerList, UnitDetail, UnitList
from .exports import MasterExport
from .imports import MasterImport

prefix = "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/"
urlpatterns = [
    path(prefix + "master-data/export/<str:collection>/", MasterExport.as_view()),
    path(prefix + "master-data/import/<str:collection>/", MasterImport.as_view()),
    path(prefix + "units/", UnitList.as_view()),
    path(prefix + "units/<uuid:record_id>/", UnitDetail.as_view()),
    path(prefix + "items/", ItemList.as_view()),
    path(prefix + "items/<uuid:record_id>/", ItemDetail.as_view()),
    path(prefix + "partners/", PartnerList.as_view()),
    path(prefix + "partners/<uuid:record_id>/", PartnerDetail.as_view()),
]
