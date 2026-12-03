from django.urls import path

from .api import (
    CancelView,
    DecisionView,
    PolicyView,
    RequisitionDetail,
    RequisitionList,
    SubmitView,
)
from .fulfillment_api import (
    OrderCancel,
    OrderDetail,
    OrderList,
    ReceiptPost,
    ReceiptReverse,
    StockBalances,
    StockLedger,
    WarehouseDetail,
    WarehouseList,
)
from .inventory_api import (
    CountSheetCsv,
    CountSheetImport,
    IssueSheetCsv,
    IssueSheetImport,
    OpeningStockCsv,
    OpeningStockImport,
    ReceiptReturnSource,
    StockCorrections,
    StockDocumentDetail,
    StockDocumentList,
    StockDocumentReverse,
    TransferSheetCsv,
    TransferSheetImport,
)
from .order_export import PurchaseOrdersExport
from .requisition_import_api import RequisitionCsv, RequisitionImport
from .stock_card import StockCard
from .stock_export import StockBalancesExport, StockCardExport

prefix = "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/"
urlpatterns = [
    path(prefix + "requisition-policy/", PolicyView.as_view()),
    path(prefix + "requisitions/", RequisitionList.as_view()),
    path(prefix + "requisitions/csv/", RequisitionCsv.as_view()),
    path(prefix + "requisitions/import/", RequisitionImport.as_view()),
    path(prefix + "requisitions/<uuid:record_id>/", RequisitionDetail.as_view()),
    path(prefix + "requisitions/<uuid:record_id>/submit/", SubmitView.as_view()),
    path(prefix + "requisitions/<uuid:record_id>/decide/", DecisionView.as_view()),
    path(prefix + "requisitions/<uuid:record_id>/cancel/", CancelView.as_view()),
]

urlpatterns += [
    path(prefix + "warehouses/", WarehouseList.as_view()),
    path(prefix + "warehouses/<uuid:record_id>/", WarehouseDetail.as_view()),
    path(prefix + "purchase-orders/", OrderList.as_view()),
    path(prefix + "purchase-orders/export/", PurchaseOrdersExport.as_view()),
    path(prefix + "purchase-orders/<uuid:record_id>/", OrderDetail.as_view()),
    path(prefix + "purchase-orders/<uuid:record_id>/cancel/", OrderCancel.as_view()),
    path(prefix + "purchase-orders/<uuid:record_id>/receipts/", ReceiptPost.as_view()),
    path(prefix + "purchase-receipts/<uuid:record_id>/reverse/", ReceiptReverse.as_view()),
    path(prefix + "stock-balances/", StockBalances.as_view()),
    path(prefix + "stock-balances/export/", StockBalancesExport.as_view()),
    path(prefix + "stock-movements/", StockLedger.as_view()),
    path(prefix + "stock-movements/card/", StockCard.as_view()),
    path(prefix + "stock-movements/card/export/", StockCardExport.as_view()),
]

urlpatterns += [
    path(prefix + "stock-documents/", StockDocumentList.as_view()),
    path(prefix + "stock-documents/transfer/csv/", TransferSheetCsv.as_view()),
    path(prefix + "stock-documents/transfer/import/", TransferSheetImport.as_view()),
    path(prefix + "stock-documents/issue/csv/", IssueSheetCsv.as_view()),
    path(prefix + "stock-documents/issue/import/", IssueSheetImport.as_view()),
    path(prefix + "stock-corrections/", StockCorrections.as_view()),
    path(prefix + "stock-corrections/count/csv/", CountSheetCsv.as_view()),
    path(prefix + "stock-corrections/count/import/", CountSheetImport.as_view()),
    path(prefix + "stock-corrections/opening/csv/", OpeningStockCsv.as_view()),
    path(prefix + "stock-corrections/opening/import/", OpeningStockImport.as_view()),
    path(prefix + "stock-documents/<uuid:record_id>/", StockDocumentDetail.as_view()),
    path(prefix + "stock-documents/<uuid:record_id>/reverse/", StockDocumentReverse.as_view()),
    path(
        prefix + "purchase-receipts/<uuid:record_id>/return-source/", ReceiptReturnSource.as_view()
    ),
]
