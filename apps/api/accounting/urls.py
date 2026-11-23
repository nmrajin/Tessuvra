from django.urls import path

from .api import (
    AccountDetail,
    AccountList,
    JournalCancel,
    JournalDetail,
    JournalList,
    JournalPost,
    JournalReverse,
    PeriodDetail,
    PeriodList,
    PeriodState,
    SetupView,
    TrialBalance,
)
from .payables_api import (
    BillableReceipts,
    PayableDetail,
    PayableList,
    PayableReceipt,
    PayableReverse,
    PayableSetupView,
    PayableSummary,
    PendingCredits,
    SupplierAging,
)
from .valuation_api import PostingDetail, PostingList, ValuationSetupView, ValueReport

prefix = "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/"
urlpatterns = [
    path(prefix + "payable-setup/", PayableSetupView.as_view()),
    path(prefix + "payables/", PayableList.as_view()),
    path(prefix + "payables/receipts/", BillableReceipts.as_view()),
    path(prefix + "payables/summary/", PayableSummary.as_view()),
    path(prefix + "payables/aging/", SupplierAging.as_view()),
    path(prefix + "payables/receipts/<uuid:record_id>/", PayableReceipt.as_view()),
    path(prefix + "payables/<uuid:record_id>/", PayableDetail.as_view()),
    path(prefix + "payables/<uuid:record_id>/reverse/", PayableReverse.as_view()),
    path(prefix + "payables/<uuid:record_id>/pending-credits/", PendingCredits.as_view()),
    path(prefix + "stock-valuation/", ValuationSetupView.as_view()),
    path(prefix + "stock-postings/", PostingList.as_view()),
    path(prefix + "stock-postings/<int:record_id>/", PostingDetail.as_view()),
    path(prefix + "stock-values/", ValueReport.as_view()),
    path(prefix + "ledger/", SetupView.as_view()),
    path(prefix + "accounts/", AccountList.as_view()),
    path(prefix + "accounts/<uuid:record_id>/", AccountDetail.as_view()),
    path(prefix + "accounting-periods/", PeriodList.as_view()),
    path(prefix + "accounting-periods/<uuid:record_id>/", PeriodDetail.as_view()),
    path(prefix + "accounting-periods/<uuid:record_id>/state/", PeriodState.as_view()),
    path(prefix + "journals/", JournalList.as_view()),
    path(prefix + "journals/<uuid:record_id>/", JournalDetail.as_view()),
    path(prefix + "journals/<uuid:record_id>/post/", JournalPost.as_view()),
    path(prefix + "journals/<uuid:record_id>/cancel/", JournalCancel.as_view()),
    path(prefix + "journals/<uuid:record_id>/reverse/", JournalReverse.as_view()),
    path(prefix + "trial-balance/", TrialBalance.as_view()),
]
