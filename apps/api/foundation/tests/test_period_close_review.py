from datetime import timedelta

import pytest
from django.db import IntegrityError, transaction

from accounting.banking import import_statement, resolve
from accounting.models import AccountingPeriod
from accounting.services import LedgerConflict, post_journal, save_account, save_period
from foundation.tenancy import tenant_scope

from .test_accounting import DAY, draft, setup
from .test_bank_reconciliation import body_for

pytestmark = pytest.mark.django_db


def urls(company, period):
    root = (
        f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
        f"accounting-periods/{period.pk}/"
    )
    return root + "close-review/", root + "state/"


def test_close_review_lists_and_blocks_unfinished_work(world):
    state = setup(world, independent=False)
    owner, _, company, _, period, _, client = state
    other_account = save_account(
        owner,
        company.pk,
        {"code": "BANK-OTHER", "name": "Separate bank", "kind": "asset", "is_active": True},
    )
    before = period.starts_on - timedelta(days=1)
    import_statement(
        owner,
        company.pk,
        **{
            **body_for(state),
            "account_id": other_account.pk,
            "starts_on": before,
            "ends_on": before,
        },
    )
    statement, _ = import_statement(owner, company.pk, **body_for(state))
    journal = draft(state)
    review, update = urls(company, period)
    close = {"version": 1, "is_closed": True, "note": "Close the reviewed period"}
    data = client.get(review).data
    assert not data["can_close"]
    assert data["draft_count"] == data["open_bank_count"] == 1
    assert [item["id"] for item in data["drafts"]] == [str(journal.pk)]
    assert [item["id"] for item in data["open_bank_statements"]] == [str(statement.pk)]
    assert client.post(update, close, format="json").status_code == 409
    post_journal(owner, company.pk, journal.pk, 1)
    assert client.get(review).data["draft_count"] == 0
    assert client.post(update, close, format="json").status_code == 409
    resolve(owner, company.pk, statement.pk, void_reason="Retire the test import")
    assert client.get(review).data["can_close"]
    posted = client.post(update, close, format="json")
    assert posted.status_code == 200 and posted.data["is_closed"]
    assert not client.get(review).data["can_close"]


@pytest.mark.django_db(transaction=True)
def test_postgres_period_guard_checks_banks_and_closed_date_edits(world, runtime_role):
    state = setup(world, independent=False)
    owner, _, company, _, period, _, _ = state
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        statement, _ = import_statement(owner, company.pk, **body_for(state))
        with pytest.raises(IntegrityError, match="overlapping open bank"), transaction.atomic():
            AccountingPeriod.objects.filter(pk=period.pk).update(is_closed=True)
        resolve(owner, company.pk, statement.pk)
        AccountingPeriod.objects.filter(pk=period.pk).update(is_closed=True)
        with pytest.raises(IntegrityError, match="Reopen the period"), transaction.atomic():
            AccountingPeriod.objects.filter(pk=period.pk).update(starts_on=DAY)
        with pytest.raises(LedgerConflict, match="Reopen the period"):
            save_period(
                owner,
                company.pk,
                {
                    "code": period.code,
                    "name": period.name,
                    "starts_on": DAY,
                    "ends_on": period.ends_on,
                },
                record_id=period.pk,
                expected_version=period.version,
            )


def test_existing_closed_period_can_be_reopened_after_late_bank_import(world):
    state = setup(world, independent=False)
    owner, _, company, _, period, _, client = state
    review, update = urls(company, period)
    fields = {"version": 1, "is_closed": True, "note": "Close an empty period"}
    assert client.post(update, fields, format="json").status_code == 200
    statement, _ = import_statement(owner, company.pk, **body_for(state))
    assert client.get(review).data["open_bank_count"] == 1
    opened = client.post(
        update,
        {
            "version": 2,
            "is_closed": False,
            "note": "Review the late statement",
        },
        format="json",
    )
    assert opened.status_code == 200 and not opened.data["is_closed"]
    assert client.post(update, {**fields, "version": 3}, format="json").status_code == 409
    resolve(owner, company.pk, statement.pk)
    assert client.post(update, {**fields, "version": 3}, format="json").status_code == 200
