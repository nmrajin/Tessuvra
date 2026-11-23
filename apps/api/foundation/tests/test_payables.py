import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from django.db import IntegrityError, connection, connections, transaction

from accounting.models import JournalEntry, JournalLine, PayableEntry, PayableSetup
from accounting.payables import ACCOUNT_KINDS, configure, post, reverse
from accounting.services import LedgerConflict, reverse_journal, save_account, set_period_state
from accounting.valuation import company_day
from foundation.tenancy import _database_scope, tenant_scope
from purchasing.fulfillment import reverse_receipt
from purchasing.inventory import reverse_document

from .test_valuation import configured, receive, return_stock

pytestmark = pytest.mark.django_db


def supplier_setup(world):
    state = configured(world)
    owner, company, *_ = state
    accounts = {}
    for index, (field, kind) in enumerate(ACCOUNT_KINDS.items()):
        accounts[f"{field}_id"] = save_account(
            owner,
            company.pk,
            {"code": f"AP{index}", "name": field, "kind": kind, "is_active": True},
        ).pk
    setup, _ = configure(owner, company.pk, accounts)
    return state, setup


def command(state, kind, source, amount, reference, token=None):
    owner, company, *_ = state
    return post(
        owner,
        company.pk,
        kind,
        source.pk,
        token or uuid.uuid4(),
        reference,
        amount,
        due_date=company_day(company) if kind == "bill" else None,
    )


def ledger_net(account):
    return sum(
        (line.credit - line.debit for line in JournalLine.objects.filter(account=account)),
        Decimal(0),
    )


@pytest.mark.parametrize("mode", ["saas", "standalone"])
def test_supplier_invoice_return_credit_and_payment(world, settings, mode):
    state, setup = supplier_setup(world)
    owner, company, _, _, order, client, accounts, _ = state
    settings.ERP_DEPLOYMENT_MODE = mode
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/payables/"
    receipt = receive(state, "2")
    assert client.get(prefix + "receipts/").json()["results"][0]["id"] == str(receipt.pk)
    match = client.get(prefix + f"receipts/{receipt.pk}/")
    assert match.status_code == 200, match.data
    assert match.json()["accrual"] == "24.6900"
    token = uuid.uuid4()
    body = {
        "kind": "bill",
        "source_id": str(receipt.pk),
        "client_token": str(token),
        "reference": "sup-101",
        "amount": "27.00",
        "due_date": str(company_day(company)),
    }
    result = client.post(prefix, body, format="json")
    assert result.status_code == 201, result.data
    bill = PayableEntry.objects.get(pk=result.json()["id"])
    assert result.json()["outstanding"] == "27.0000"
    assert client.post(prefix, {**body, "amount": "27"}, format="json").status_code == 200
    with pytest.raises(LedgerConflict, match="without a supplier bill"):
        command(state, "bill", receipt, "27", "DUPLICATE")
    order.refresh_from_db()
    with pytest.raises(LedgerConflict, match="linked supplier accounting"):
        reverse_receipt(
            owner, company.pk, receipt.pk, receipt.version, order.version, "Correct receipt"
        )
    assert ledger_net(setup.payable_account) == 27
    assert ledger_net(setup.variance_account) == Decimal("-2.31")
    returned = return_stock(state, receipt)
    assert client.get(prefix + f"{bill.pk}/pending-credits/").json()["count"] == 1
    with pytest.raises(LedgerConflict, match="before paying"):
        command(state, "payment", bill, "5", "BANK-1")
    credit, _ = command(state, "credit", returned, "13.00", "CREDIT-1")
    with pytest.raises(LedgerConflict, match="linked supplier accounting"):
        reverse_document(owner, company.pk, returned.pk, 1, "Correct return")
    assert client.get(prefix + f"{bill.pk}/pending-credits/").json()["count"] == 0
    with pytest.raises(LedgerConflict, match="exceeds"):
        command(state, "payment", bill, "14.01", "BANK-1")
    payment, _ = command(state, "payment", bill, "14", "BANK-1")
    assert client.get(prefix + "summary/").json()["total"] == "0.0000"
    assert client.get(prefix + f"{bill.pk}/").json()["outstanding"] == "0.0000"
    assert ledger_net(setup.payable_account) == 0
    assert ledger_net(setup.bank_account) == 14
    with pytest.raises(LedgerConflict):
        reverse_journal(
            owner, company.pk, payment.journal_id, 2, company_day(company), "Wrong command"
        )
    with pytest.raises(LedgerConflict, match="active credit notes and payments"):
        reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Wrong invoice")
    reverse(owner, company.pk, payment.pk, uuid.uuid4(), "Payment void")
    reverse(owner, company.pk, credit.pk, uuid.uuid4(), "Duplicate supplier credit")
    reversal, _ = reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Wrong invoice")
    assert reversal.journal.reverses_id == bill.journal_id
    assert client.get(prefix + "summary/").json()["difference"] == "0.0000"
    assert client.get(prefix + f"{bill.pk}/").json()["outstanding"] is None


def test_credit_after_paid_bill_preserves_supplier_credit(world):
    state, setup = supplier_setup(world)
    receipt = receive(state, "2")
    bill, _ = command(state, "bill", receipt, "24.69", "INVOICE")
    command(state, "payment", bill, "24.69", "PAYMENT")
    returned = return_stock(state, receipt)
    command(state, "credit", returned, "12.35", "CREDIT")
    assert ledger_net(setup.payable_account) == Decimal("-12.35")
    with pytest.raises(LedgerConflict, match="exceeds"):
        command(state, "payment", bill, "1", "OTHER")


def test_closed_period_rolls_back_supplier_entry_and_retry(world):
    state, _ = supplier_setup(world)
    owner, company, *_, period = state
    receipt = receive(state)
    set_period_state(owner, company.pk, period.pk, 1, True, "Period closed")
    token = uuid.uuid4()
    with pytest.raises(LedgerConflict, match="open accounting period"):
        command(state, "bill", receipt, "12.35", "BILL", token)
    assert not PayableEntry.objects.exists()
    assert not JournalEntry.objects.filter(origin="payable").exists()
    set_period_state(owner, company.pk, period.pk, 2, False, "Accounting correction")
    assert command(state, "bill", receipt, "12.35", "BILL", token)[1]


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_payments_cannot_overpay(world):
    if connection.vendor != "postgresql":
        pytest.skip("A real company row lock is required.")
    state, _ = supplier_setup(world)
    owner, company, *_ = state
    receipt = receive(state)
    bill, _ = command(state, "bill", receipt, "12.35", "BILL")
    start = Barrier(2)

    def attempt(number):
        try:
            start.wait(timeout=10)
            with tenant_scope(owner, company.tenant_id):
                return command(state, "payment", bill, "10", f"BANK-{number}")[0].pk
        except LedgerConflict:
            return None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(result is not None for result in pool.map(attempt, range(2))) == 1


@pytest.mark.django_db(transaction=True)
def test_postgres_payables_protected_under_runtime_role(world, runtime_role):
    state, setup = supplier_setup(world)
    owner, company, *_ = state
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        receipt = receive(state)
        bill, _ = command(state, "bill", receipt, "12.35", "BILL")
        with pytest.raises(IntegrityError), transaction.atomic():
            PayableEntry.objects.filter(pk=bill.pk).update(amount=9)
        with pytest.raises(IntegrityError), transaction.atomic():
            PayableSetup.objects.filter(pk=setup.pk).delete()
        with _database_scope(None):
            assert not PayableSetup.all_objects.exists()
            assert not PayableEntry.all_objects.exists()


def test_supplier_aging_applies_cutoff_and_due_date_buckets(world, monkeypatch):
    from datetime import timedelta

    state, setup = supplier_setup(world)
    owner, company, _, _, _, client, _, _ = state
    today = company_day(company)
    receipt = receive(state, "2")
    bill, _ = post(
        owner,
        company.pk,
        "bill",
        receipt.pk,
        uuid.uuid4(),
        "AGING-1",
        "24.69",
        due_date=today - timedelta(days=31),
    )
    monkeypatch.setattr(
        "accounting.payables.company_day", lambda company: today + timedelta(days=1)
    )
    command(state, "payment", bill, "10", "AGING-PAYMENT")
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/payables/aging/"

    previous = client.get(prefix, {"as_of": today})
    assert previous.status_code == 200, previous.data
    earlier = previous.json()
    assert earlier["count"] == 1
    assert earlier["totals"]["overdue_31_60"] == "24.6900"
    assert earlier["ledger_total"] == "24.6900" and earlier["difference"] == "0.0000"
    report = client.get(prefix, {"as_of": today + timedelta(days=1)}).json()
    assert report["results"][0]["supplier_name"] == "Supplier"
    assert report["results"][0]["overdue_31_60"] == "14.6900"
    assert report["ledger_total"] == "14.6900" and report["difference"] == "0.0000"


def test_supplier_aging_separates_credits_after_settlement(world):
    state, setup = supplier_setup(world)
    owner, company, _, _, _, client, _, _ = state
    receipt = receive(state, "2")
    bill, _ = command(state, "bill", receipt, "24.69", "AGING-2")
    command(state, "payment", bill, "24.69", "AGING-PAID")
    returned = return_stock(state, receipt)
    command(state, "credit", returned, "12.35", "AGING-CREDIT")
    path = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/payables/aging/"
    report = client.get(path, {"as_of": company_day(company)}).json()
    assert report["totals"]["current"] == "0.0000"
    assert report["totals"]["supplier_credits"] == "12.3500"
    assert report["totals"]["net"] == "-12.3500"
    assert report["ledger_total"] == "-12.3500" and report["difference"] == "0.0000"
