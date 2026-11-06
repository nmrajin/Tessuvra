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

prefix = "tenants/<uuid:tenant_id>/companies/<uuid:company_id>/"
urlpatterns = [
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
